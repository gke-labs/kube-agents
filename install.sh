#!/usr/bin/env bash
# ==============================================================================
# 🤖 Kubernetes Agentic Harness (kube-agents) Zero-Friction Installer
# ==============================================================================
# Usage (Interactive):
#   curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash
#
# Usage (AI Agents & Non-Interactive Automation):
#   curl -fsSL https://raw.githubusercontent.com/gke-labs/kube-agents/<RELEASE_VERSION>/install.sh | bash -s -- \
#     --non-interactive --gcp-project-id="my-gcp-project" --gke-cluster-name="platform-agent-host"
#
# Designed for Google Cloud Shell, Linux, macOS, and AI Agent harnesses.
# ==============================================================================

set -Eeuo pipefail

# This script's own name, for the abort banner when it runs piped through
# stdin (curl | bash): bash then has no file to name its frames after.
INSTALL_SCRIPT_NAME="install.sh"

# ─── Install sources ──────────────────────────────────────────────────────────
# Where the sources come from when this script runs alone (curl | bash) and
# where it puts them. upgrade.sh and uninstall.sh carry the same URL for the
# same reason -- each front door needs it before it has a checkout to read it
# from -- and tests/test_install_script.py pins the three equal.
KUBE_AGENTS_REPO_URL="https://github.com/gke-labs/kube-agents.git"
# A function rather than a constant so that HOME expands only when a clone is
# needed: a run from a checkout never clones, and HOME is unset in some
# service environments (a systemd system unit, a container with no passwd
# entry), where `set -u` would otherwise stop the script on this line.
kube_agents_clone_dir() { printf '%s/kube-agents' "${HOME:?the installer clones its sources under HOME when it does not run from a checkout}"; }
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
readonly RELEASE_BUNDLE_VERSION_KEY_RE='^version='
readonly RELEASE_BUNDLE_TAG_KEY_RE='^tag='
readonly BAKED_RELEASE_VERSION_LINE_RE='^BAKED_RELEASE_VERSION='
# Root scripts stamped by package_release_bundle.sh, ordered with install.sh
# last so `curl -o install.sh …/<new>/install.sh` inside an older unpacked
# bundle reads the untouched siblings' stamp instead of the downloaded file's.
KUBE_AGENTS_STAMPED_SCRIPTS=("upgrade.sh" "uninstall.sh" "install.sh")
readonly KUBE_AGENTS_STAMPED_SCRIPTS
# The github-token-minter release whose CLI imports the App key
# (import_github_pem): the repository the CLI is cloned from, its tag, and the
# directory the manual recipe names. A git tag, not an image, so it is not in
# images.json.
MINTY_CLI_REPO_URL="https://github.com/abcxyz/github-token-minter.git"
MINTY_CLI_GIT_TAG="v2.7.1"
MINTY_CLI_MANUAL_CLONE_DIR="/tmp/minty"
SPINNER_INTERVAL_SECS="0.2"

# Node pool metadata migration dynamic timeout and polling parameters (#1286).
# GKE rolling node updates cordon, drain, and recreate nodes sequentially (~4-5m
# per node), so pools with >5 nodes regularly exceed gcloud's hardcoded 30m
# client wait window. Allow environment overrides so tests can run in milliseconds.
readonly NODE_POOL_UPDATE_MIN_TIMEOUT_SECS="${NODE_POOL_UPDATE_MIN_TIMEOUT_SECS:-1800}"
readonly NODE_POOL_UPDATE_PER_NODE_TIMEOUT_SECS="${NODE_POOL_UPDATE_PER_NODE_TIMEOUT_SECS:-300}"
readonly NODE_POOL_UPDATE_EXTENSION_SECS="${NODE_POOL_UPDATE_EXTENSION_SECS:-300}"
readonly NODE_POOL_UPDATE_MAX_TIMEOUT_SECS="${NODE_POOL_UPDATE_MAX_TIMEOUT_SECS:-7200}"
readonly NODE_POOL_UPDATE_POLL_INTERVAL_SECS="${NODE_POOL_UPDATE_POLL_INTERVAL_SECS:-15}"
readonly NODE_POOL_UPDATE_POLL_MAX_RETRIES="${NODE_POOL_UPDATE_POLL_MAX_RETRIES:-3}"
readonly GKE_OP_STATUS_DONE="DONE"
readonly GKE_OP_STATUS_RUNNING="RUNNING"
# What a run records about NetworkPolicy enforcement on the cluster it installs
# onto: the install report's network_policy_enforcement field carries one of the
# three values, and the composition stamps the third onto the PlatformAgent as
# the annotation, so the choice to install without enforcement outlives the
# terminal (issue #1682).
readonly NETWORK_POLICY_ENFORCEMENT_ANNOTATION="kubeagents.x-k8s.io/network-policy-enforcement"
readonly NP_ENFORCEMENT_ENFORCED="enforced"
readonly NP_ENFORCEMENT_ENABLED_BY_INSTALL="enabled-by-install"
readonly NP_ENFORCEMENT_ABSENT_ACCEPTED="absent-accepted"
# The image defaults of the three daily alert ceilings that count alerts, for
# the closing summary only: no apply reads them. session_kv_server.py is their
# home, and tests/test_install_script.py holds these equal to it. The Info
# bucket counts nothing, so the summary leaves it to the docs page.
readonly ALERT_DAILY_LIMIT_DEFAULT_CRITICAL=10
readonly ALERT_DAILY_LIMIT_DEFAULT_WARNING=5
readonly ALERT_DAILY_LIMIT_DEFAULT_DRIFT=20
readonly ALERT_DAILY_LIMIT_DOCS_URL="https://kubeagents.dev/concepts/chatops/#daily-alert-ceiling"
# Where the closing summary sends an operator whose Helm values open the web
# console to an ingress gateway. The installer does not read those values.
readonly WEB_CONSOLE_GATEWAY_DOCS_URL="https://kubeagents.dev/deploy/web-console/#open-it-to-an-ingress-gateway"
# What the closing summary reads from the first PlatformAgent of the
# namespace, with | between the fields: its name,
# spec.harness.eventWatcher.enabled, spec.harness.driftDetector.enabled, the
# name of a WATCHER_ALERT_EXCLUDE entry of spec.deployment.env, and
# spec.harness.eventWatcher.alertExclude. The operator takes that entry when
# the list is empty. A name and a boolean hold no |, and the exclude list
# comes last. EVENT_WATCHER_STATE_UNREAD is what live_event_watcher_state
# prints when the read failed.
readonly EVENT_WATCHER_STATE_JSONPATH='{.items[0].metadata.name}|{.items[0].spec.harness.eventWatcher.enabled}|{.items[0].spec.harness.driftDetector.enabled}|{.items[0].spec.deployment.env[?(@.name=="WATCHER_ALERT_EXCLUDE")].name}|{.items[0].spec.harness.eventWatcher.alertExclude}'
readonly EVENT_WATCHER_STATE_UNREAD="unread"
# How kubectl prints an alertExclude list that holds no rule.
readonly EVENT_WATCHER_NO_EXCLUDE_RULES="[]"
# Where read_recorded_install_env_values parks what one evaluation of
# install.env found, mangled onto the key. A key the file can assign is a shell
# name, so the mangled slot is one too.
readonly RECORDED_VALUE_PREFIX="_RECORDED_INSTALL_ENV_VALUE_"
readonly RECORDED_SET_PREFIX="_RECORDED_INSTALL_ENV_SET_"
# The file those slots hold answers for, and the keys parked so far.
RECORDED_INSTALL_ENV_FILE=""
RECORDED_INSTALL_ENV_KEYS=""
# The report field's key, and the value in the report until a run has decided.
readonly NETWORK_POLICY_REPORT_FIELD="network_policy_enforcement"
NETWORK_POLICY_ENFORCEMENT=""
# Whether note_stale_network_policy_acceptance has spoken this run.
NETWORK_POLICY_STALE_ACCEPTANCE_NOTED="false"
# How check_flag_against_install_env compares a typed chat flag with the key
# install.env records: a boolean read through is_truthy, a literal string, a
# list read through hcl_csv_list (the form write_tfvars_from_state renders), or
# a credential, whose value is never printed and whose home is the live Secret
# rather than the file.
readonly INSTALL_ENV_FLAG_KIND_BOOL="bool"
readonly INSTALL_ENV_FLAG_KIND_STRING="string"
readonly INSTALL_ENV_FLAG_KIND_LIST="list"
readonly INSTALL_ENV_FLAG_KIND_CREDENTIAL="credential"
# The keys among those that the Day-2 menu's chat screen edits and its Save &
# Apply writes, so a refusal names --menu only where the menu can make the
# edit. Not CHAT_TOPIC_NAME, which the panel saves as loaded and never asks
# about, and not SLACK_ENABLED: the panel turns Slack on without asking for
# the tokens, and its apply does not check for them.
readonly INSTALL_ENV_KEYS_THE_MENU_SAVES="GOOGLE_CHAT_ENABLED ALLOWED_USERS GOOGLE_CHAT_HOME_CHANNEL"
# The flags held to install.env that this run typed (the chat flags), one
# KEY|FLAG|KIND|PARAM|DEFAULT_VAR line each,
# noted by parse_args; and the keys among them that install.env does not
# assign, for record_flags_into_install_env to append once the run commits.
INSTALL_ENV_FLAGS_TYPED=""
INSTALL_ENV_KEYS_TO_RECORD=""
# Those keys with their companions, toggles last (resolve_install_env_record_keys).
INSTALL_ENV_RECORD_KEYS=""
# The keys of the GitLab token Secret, and the server-side-apply field manager
# that writes each one. The write token is "token" (ForgeCredentialsTokenKey
# in gitspec.go). The optional read-only token, for context repositories, is
# "read-token". Each key has its own manager: an apply that leaves out a field
# its manager applied before deletes that field. So a run without
# GITLAB_READ_TOKEN_FILE never deletes the read token.
readonly GITLAB_TOKEN_SECRET_KEY="token"
readonly GITLAB_READ_TOKEN_SECRET_KEY="read-token"
readonly GITLAB_TOKEN_FIELD_MANAGER="kube-agents-installer"
readonly GITLAB_READ_TOKEN_FIELD_MANAGER="kube-agents-installer-read-token"
readonly STOCKOUT_INVESTIGATOR_PROMPT_DESC="GKE Stockout Investigator watches cluster-autoscaler noScaleUp Cloud Logging events for capacity or quota failures, diagnoses the root cause, and opens a GitOps remediation PR or posts diagnostics to your chat channel."
readonly STOCKOUT_INVESTIGATOR_NO_HOME_CHANNEL_NOTE="No Google Chat or Slack home channel is configured yet, so proactive stockout alerts cannot be delivered immediately (they stay queued in HomeChannelUnset until a home channel is set); defaulting to No."
readonly STOCKOUT_INVESTIGATOR_PROMPT_LABEL="Enable GKE Stockout Investigator for automated scale-up failure diagnostics?"
readonly INSTALL_SIZING_PROFILE_DEFAULT="auto"
readonly INSTALL_SIZING_PROFILE_VALUES="small medium fleet auto"
readonly INSTALL_SIZING_PROFILE_CHOICES="small | medium | fleet | auto"
readonly INSTALL_GKE_CLUSTER_MODE_STANDARD="standard"
readonly INSTALL_GKE_SIZING_PROFILE_FLEET="fleet"
readonly INSTALL_DEFAULT_SIZING_FLEET_CLUSTER_THRESHOLD=25

# ─── ANSI Colors & Terminal Responsive Helpers ─────────────────────────────────
# A function because scripts/installer/common.sh defines the same variables
# unconditionally: sourcing it would re-enable colour under NO_COLOR or in a pipe,
# so the installer re-applies its own policy afterwards.
configure_colors() {
  if [ -n "${NO_COLOR:-}" ] || [ ! -t 1 ]; then
    C_CYAN='' C_GREEN='' C_YELLOW='' C_MAGENTA='' C_RED='' C_RESET='' C_BOLD='' C_UNDERLINE=''
  else
    # Use \033 rather than \e: bash 3.2 (the /bin/bash macOS ships) does not
    # expand \e in `echo -e`, so the raw escapes leak into the terminal.
    C_CYAN='\033[96m' C_GREEN='\033[92m' C_YELLOW='\033[93m' C_MAGENTA='\033[95m' C_RED='\033[91m' C_RESET='\033[0m' C_BOLD='\033[1m' C_UNDERLINE='\033[4m'
  fi
}
configure_colors

# Defined here, ahead of everything that reports, because loading install.env
# below is the first thing this script does and it has to be able to say so.
# scripts/installer/common.sh defines its own print_* helpers formatted for
# the state file, so source_provisioning_helpers re-applies these afterwards.
define_print_helpers() {
  print_step() { echo -e "\n${C_MAGENTA}${C_BOLD}>>> $1 <<<${C_RESET}"; }
  print_success() { echo -e "  ${C_GREEN}✓ $1${C_RESET}"; }
  print_info() { echo -e "  ${C_CYAN}ℹ $1${C_RESET}"; }
  print_warning() { echo -e "  ${C_YELLOW}⚠ $1${C_RESET}"; }
  print_error() { echo -e "  ${C_RED}✗ $1${C_RESET}"; }
}
define_print_helpers

# ─── Process Lock File & Error Trap Handling ────────────────────────────────
LOCK_FILE="${KUBE_AGENTS_LOCK_FILE:-/tmp/kube-agents-install.lock}"
if [ "${KUBE_AGENTS_SOURCE_ONLY:-false}" != "true" ] && command -v flock >/dev/null 2>&1; then
  if ( : >"$LOCK_FILE" ) 2>/dev/null && exec 200>"$LOCK_FILE"; then
    if ! flock -n 200 2>/dev/null; then
      echo -e "  \033[93m⚠ Another instance of kube-agents installer is currently running. Exiting.\033[0m" >&2
      exit 1
    fi
  fi
fi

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
  # number sent the reader to that line of install.sh instead. Piped through
  # stdin, bash labels this script's frames `main` (bash 5.2), after $0 (bash
  # 5.3, measured: `bash` for the documented one-liner, `/bin/bash` when the
  # interpreter is invoked by path, `sh` where that is bash), or not at all
  # (bash 3.2); all read as the script by name. The $0 of a stdin or -c
  # script is the shell as invoked, and resolves to the running interpreter,
  # $BASH; a frame run from a file (`bash ./install.sh`) is labelled $0 on
  # every bash too, and that $0 is the script, not $BASH, which keeps its
  # path. A sourced file is never $0, whatever it is named.
  local source_file="${BASH_SOURCE[1]:-}"
  case "$source_file" in
    ""|main) source_file="$INSTALL_SCRIPT_NAME" ;;
    "$0")
      if [ "$(command -v -- "$0" 2>/dev/null || true)" = "$BASH" ]; then
        source_file="$INSTALL_SCRIPT_NAME"
      fi
      ;;
  esac
  local func_name="${FUNCNAME[1]:-main}"
  echo -e "\n\033[91m\033[1m✗ Error encountered at ${source_file}:${line_no} in ${func_name} (exit code ${exit_code}): ${bash_cmd}\033[0m" >&2
  write_json_report "FAILED" "${line_no}" "${bash_cmd}" 2>/dev/null || true
  # A half-written install.env must not be left where the next run would load
  # it. The real file is only ever moved into place complete.
  if [ -n "${INSTALL_ENV_FILE:-}" ] && [ -f "${INSTALL_ENV_FILE}.tmp" ]; then
    rm -f -- "${INSTALL_ENV_FILE}.tmp"
  fi
  # Same for the tfvars the generator was midway through writing. It is mode
  # 600 and carries every secret the run was given, and it is named one
  # character from the file the next reader would open. write_tfvars_from_state
  # publishes the path while the write is in flight and clears it after the mv.
  if [ -n "${TFVARS_TMP_FILE:-}" ] && [ -f "${TFVARS_TMP_FILE}" ]; then
    rm -f -- "${TFVARS_TMP_FILE}"
  fi
  exit "$exit_code"
}
trap 'on_error $? $LINENO "$BASH_COMMAND"' ERR

# Sourced/baked release version. On developer checkouts (main), this is empty.
# Release automation stamps this value (e.g. BAKED_RELEASE_VERSION="0.2.0") when publishing a GA release.
BAKED_RELEASE_VERSION=""

# ─── Install Defaults (install.defaults.env) ──────────────────────────────────
# Sourced before the parameter block so the DEFAULT_* values are in scope where
# the parameters are declared, and no default has to be spelled a second time
# here. Without `set -a`: these are the project's defaults, not the install's
# configuration, and they must not enter the environment Terraform sees.
#
# Absent when install.sh is downloaded on its own (curl | bash), where there is
# no checkout yet. That is not fatal — resolve_shared_defaults applies the same
# values once the workspace step has cloned the repository and sourced
# installer_common.sh, which reads this same file. Same source either way.
_install_defaults_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || echo "")"
if [ -n "$_install_defaults_dir" ] && [ -r "${_install_defaults_dir}/install.defaults.env" ]; then
  # shellcheck source=install.defaults.env disable=SC1091
  . "${_install_defaults_dir}/install.defaults.env"
fi
unset _install_defaults_dir

# ─── Install Configuration Input (install.env) ────────────────────────────────
# The hand-authored record of what this install is, loaded BEFORE the parameter
# block below so that every `${VAR:-}` seed in it inherits from the file. That
# ordering is the whole mechanism: inheriting prior configuration stops being
# something each flag has to remember to do and becomes the default path.
#
# An input the installer reads and does not rewrite. It creates one at the end
# of a first install, when there is nothing there, and after that changes no
# line of it; the one thing it adds is a chat key the file lacks, from a chat
# flag, with the settings a toggle recorded true brings
# (record_flags_into_install_env). A file the documentation tells you to
# edit and the next run overwrites is
# exactly the complaint against vars.sh, whose header said "auto-generated"
# while INSTALL.md told you to hand-edit it.
#
# `set -a` rather than a K=V parser: these values have to reach
# write_tfvars_from_state and the TF_VAR_* handoff at the end of it, both of
# which read the environment. A conventional dotenv without `export` would parse
# and then not travel.
#
# Always resolves to a path, whether or not a file is there yet -- a first
# install has nothing to read, and this is also where the file gets written.
#
# The directory is the CHECKOUT the run will end up in, which under
# `curl … | bash` is not the directory the operator is standing in. There
# ${BASH_SOURCE[0]} names no file, so a script-relative path resolves to the
# invocation directory; acquire_source_repo then clones to $HOME/kube-agents
# and cd's there, and every other front door resolves the file as
# ${repo_dir}/install.env (default_install_env_file). Freezing the invocation
# directory here would put the whole configuration -- API_SERVER_KEY and the
# plaintext model keys included -- where no later run looks: upgrade.sh would
# take its fail-closed branch, and a re-run of the one-liner would rebuild
# every PARAM_* from defaults.
#
# So resolve the same repo_dir acquire_source_repo will pick, by the same test
# and in the same order, before the parameter block reads any of it. This has
# to stay in step with acquire_source_repo; the shared marker file is the
# coupling, and test_install_script.py pins the pair.
_resolve_repo_dir_for_state() {
  local script_dir
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || echo "")"
  if [ -n "$script_dir" ] && [ -f "${script_dir}/scripts/installer/installer_common.sh" ]; then
    printf '%s' "$script_dir"
  elif [ -f "scripts/installer/installer_common.sh" ]; then
    pwd
  else
    kube_agents_clone_dir
  fi
}
_state_repo_dir="$(_resolve_repo_dir_for_state)"

INSTALL_ENV_FILE="${KUBE_AGENTS_INSTALL_ENV:-}"
INSTALL_ENV_EXPLICIT="false"
if [ -n "$INSTALL_ENV_FILE" ]; then
  INSTALL_ENV_EXPLICIT="true"
  # Absolute now, while the directory is the operator's: a run with no
  # checkout clones one and cds into it before anything reads or writes this.
  case "$INSTALL_ENV_FILE" in
    /*) ;;
    *) INSTALL_ENV_FILE="$(pwd)/${INSTALL_ENV_FILE}" ;;
  esac
else
  _install_env_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || echo "")"
  # An install.env the operator actually put beside the script, or in the
  # directory they are standing in, still wins -- those are deliberate acts and
  # predate this resolution. Only when neither is there does the checkout
  # decide, which is the case that was landing outside it.
  if [ -n "$_install_env_dir" ] && [ -f "${_install_env_dir}/install.env" ]; then
    INSTALL_ENV_FILE="${_install_env_dir}/install.env"
  elif [ -f "install.env" ]; then
    INSTALL_ENV_FILE="$(pwd)/install.env"
  else
    INSTALL_ENV_FILE="${_state_repo_dir}/install.env"
  fi
  unset _install_env_dir
fi

unset _state_repo_dir

# Named apart from installer_common.sh's load_install_env, which this file
# sources later and which upgrade.sh and uninstall.sh use. The two differ on
# purpose: that one returns 1 for "no file" so a caller can report it, while
# this one runs before any helper is available and treats an explicitly named
# file that is missing as fatal. Sharing a name would leave the later
# definition silently replacing this one.
bootstrap_install_env() {
  local file="${1:-}"
  # NAMESPACE reaches terraform.tfvars, and it is a name kubectl tooling
  # commonly exports. An inherited value would put a fresh release into a
  # namespace the agent's fixed gateway endpoint does not serve, and record
  # nothing that says why, so it is cleared before the file is read (and
  # whether or not there is one). Two things may set it after that, both
  # deliberate acts rather than inherited ones: this file's own key, and
  # --agent-namespace, which main() exports over the top once parse_args has
  # run.
  unset NAMESPACE
  [ -n "$file" ] || return 0
  if [ ! -f "$file" ]; then
    if [ "$INSTALL_ENV_EXPLICIT" = "true" ]; then
      # Asked for by name and not there. That is a mistake, not a first
      # install, and continuing would provision from defaults.
      print_error "KUBE_AGENTS_INSTALL_ENV names '$file', which does not exist." >&2
      exit 1
    fi
    return 0
  fi
  # The scope keys render into the PlatformAgent and are recorded only by a
  # first install, so once this file exists it is the only way in for them,
  # as load_install_env makes it for upgrade.sh, uninstall.sh and the menu: a
  # value inherited from the shell would declare a project the file does not
  # record, applied for this run and dropped again, with its profiles, by the
  # next run from a clean shell. A first install, which has no file yet, keeps
  # the environment and records it; a typed --scope-* flag still overrides
  # for one run and is warned about.
  unset SCOPE_PROJECTS SCOPE_FOLDERS SCOPE_ORGANIZATIONS SCOPE_SHARED_VPC_HOSTS SCOPE_METRICS_SCOPES SCOPE_MAX_PROJECTS SCOPE_EXCLUDE_PROJECTS SCOPE_EXCLUDE_CLUSTERS
  # The scoped service account pool's switch and cap for the same reason: an
  # inherited SCOPED_SA_POOL_ENABLED=true would arm the pool for one run, on
  # accounts the next run from a clean shell deletes again.
  unset SCOPED_SA_POOL_ENABLED SCOPED_SA_POOL_MAX_ACCOUNTS
  # The data volume size too: an inherited PLATFORM_AGENT_STORAGE_SIZE would
  # grow both data claims for one run, and the next run from a clean shell
  # would drop the field again, leaving claims larger than the CR says.
  unset PLATFORM_AGENT_STORAGE_SIZE
  # The runtime sizing profile too: once install.env exists, only install.env
  # (or --sizing-profile) sets it.
  unset PLATFORM_AGENT_SIZING_PROFILE
  # The GitOps forge keys likewise: an inherited GITOPS_FORGE=gitlab would
  # switch a recorded GitHub install's forge for this run. --gitops-forge is
  # the per-run way in.
  unset GITOPS_FORGE GITOPS_HOST GITLAB_TOKEN_SECRET GITOPS_CA_SECRET GITOPS_IDENTITY \
    GITOPS_SWITCH_FROM_FORGE GITOPS_SWITCH_FROM_SECRET
  # Checked before sourcing: a stray quote would otherwise abort the run through
  # the ERR trap with a bash parse error and no indication of which file.
  if ! bash -n "$file" 2>/dev/null; then
    print_error "Install configuration '$file' is not valid shell and could not be loaded." >&2
    print_info "Each line is NAME=value; quote any value containing spaces." >&2
    exit 1
  fi
  # Tighten a world- or group-readable configuration before reading it. The
  # documented way to create one is `cp install.env.example install.env`, and
  # install.env.example is tracked 100644, so a stock umask 022 leaves the file
  # 0644 -- and it is where the operator then writes GEMINI_API_KEY,
  # SLACK_BOT_TOKEN, API_SERVER_KEY and the rest. Nothing else reaches it:
  # bootstrap_install_env_file returns early once the destination exists, so
  # its chmod 600 never runs, and save_env_var's is reachable only from the
  # Day-2 menu. INSTALL.md states flatly that the file is 0600, and the
  # predecessor vars.sh always was, being installer-created under umask 077.
  # Announced rather than silent: the permissions of a file the operator owns
  # are theirs to know about.
  local mode=""
  # GNU first, BSD second, and the order is load-bearing. On coreutils `-f` is
  # --file-system and takes no argument, so `stat -f '%OLp' FILE` prints a
  # multi-line filesystem block on stdout and exits 1 -- non-empty output on
  # the failure path, which the `||` chain then concatenates with the real mode
  # and the warning below prints verbatim. BSD `stat -c` fails with empty
  # stdout, so putting GNU first costs macOS nothing.
  mode="$(stat -c '%a' "$file" 2>/dev/null || stat -f '%OLp' "$file" 2>/dev/null || echo "")"
  if [ -n "$mode" ] && [ "${mode: -2}" != "00" ]; then
    if chmod 600 "$file" 2>/dev/null; then
      print_warning "Tightened permissions on ${file} to 0600 (was ${mode}); it holds credentials." >&2
    else
      print_warning "${file} is mode ${mode} and holds credentials; chmod 600 it." >&2
    fi
  fi
  set -a
  # shellcheck disable=SC1090
  . "$file"
  set +a
  # PLATFORM_AGENT_MODE once chose the component stack; every install runs the
  # A2A stack now, so the key is not read. Unset here, before anything runs
  # from the environment; step 2 says so once the shared helpers are loaded
  # (note_ignored_platform_agent_mode_key).
  unset PLATFORM_AGENT_MODE
  # Whether the file records a GitHub App: the App belongs to the GitHub host
  # the file records, so validate_github_forge_flags refuses to carry it to
  # another host. Read from the file, not the variable, which the shell can
  # also set.
  if grep -Eq "^[[:space:]]*(export[[:space:]]+)?GITHUB_APP_ID=[\"']?[0-9]" "$file" 2>/dev/null; then
    INSTALL_ENV_RECORDS_GITHUB_APP="true"
  fi
  # The same for the App's private key path. The file is sourced after the
  # shell's environment, so GITHUB_PEM_PATH is the file's value when the file
  # assigns it; when it does not, the value is one the shell exported for this
  # run, which counts as given, like --github-pem-path.
  if grep -Eq "^[[:space:]]*(export[[:space:]]+)?GITHUB_PEM_PATH=" "$file" 2>/dev/null; then
    INSTALL_ENV_RECORDS_GITHUB_PEM_PATH="true"
  fi
  # And for the minter's key ring and key, which an install.env written
  # before per-install names recorded as the project-wide defaults whether or
  # not the install ever ran a minter (minter_name_given).
  if grep -Eq "^[[:space:]]*(export[[:space:]]+)?KMS_KEYRING=" "$file" 2>/dev/null; then
    INSTALL_ENV_RECORDS_KMS_KEYRING="true"
  fi
  if grep -Eq "^[[:space:]]*(export[[:space:]]+)?KMS_KEY=" "$file" 2>/dev/null; then
    INSTALL_ENV_RECORDS_KMS_KEY="true"
  fi
  # stderr, not stdout. This runs at source time, before main(), so anything on
  # stdout here lands in front of whatever the caller went on to capture --
  # including a function's echoed return value when the test suite sources this
  # file to exercise one. It is a diagnostic either way, not data.
  print_success "Loaded install configuration from: ${file}" >&2
}
# --help needs nothing either of these loads, and both have side effects a
# request for the flag list should not pay for: bootstrap_install_env chmods a
# group-readable install.env, and it exits 1 when KUBE_AGENTS_INSTALL_ENV names
# a path that is gone -- so a shell still carrying that variable from an earlier
# run answers `./install.sh --help` with an error about a file nobody asked
# about. .agents/skills/install-kube-agents/SKILL.md calls this output the
# authoritative list of flags, so it has to survive a stale environment.
#
# Scanned here rather than in parse_args because the loads run at source time,
# before it. An exact match only: --help-me is not --help, and a value that
# merely contains the word (--gcp-project-id=help-desk) is not the flag.
wants_help_only() {
  local arg
  for arg in "$@"; do
    case "$arg" in
      -h | --help | -\?) return 0 ;;
    esac
  done
  return 1
}

if ! wants_help_only "$@"; then
  bootstrap_install_env "$INSTALL_ENV_FILE"
fi

# ─── Agentic & Automation Parameter States ────────────────────────────────────
PARAM_NON_INTERACTIVE="${NONINTERACTIVE:-false}"
PARAM_GENERATE_ONLY="${GENERATE_ONLY:-false}"
PARAM_DRY_RUN="${DRY_RUN:-false}"
PARAM_PROJECT_ID="${PROJECT_ID:-}"
PARAM_REGION="${REGION:-}"
PARAM_CLUSTER_NAME="${CLUSTER_NAME:-}"
# Only consulted when this run creates the cluster. Against one that already
# exists the tfvars generator's live probe decides the shape; see
# write_tfvars_from_state in scripts/installer/installer_common.sh. Empty
# means "not chosen yet" — the interview asks, and falls back to
# installer_common.sh's DEFAULT_CLUSTER_MODE when there is nobody to ask. The
# shape is deliberately not named here: that table is the one home for it.
PARAM_CLUSTER_MODE="${CLUSTER_MODE:-}"
# Left empty on purpose: resolved from installer_common.sh's DEFAULT_* once
# the installer helpers are sourced, so no default is spelled twice.
PARAM_MODEL_PROVIDER="${MODEL_PROVIDER:-}"
PARAM_VERTEX_PROJECT_ID="${VERTEX_PROJECT_ID:-}"
PARAM_VERTEX_LOCATION="${VERTEX_LOCATION:-}"
PARAM_VERTEX_MANAGE_SERVING_PROJECT="${VERTEX_MANAGE_SERVING_PROJECT:-}"
PARAM_GEMINI_API_KEY="${GEMINI_API_KEY:-}"
PARAM_OPENAI_API_KEY="${OPENAI_API_KEY:-}"
PARAM_ANTHROPIC_API_KEY="${ANTHROPIC_API_KEY:-}"
# openai_compatible: the server's base URL, the server pod's port (an
# in-cluster Service), the private ranges it is reached at (anything else),
# the Secret holding a CA that signs its certificate, and its optional key.
PARAM_OPENAI_COMPATIBLE_API_BASE="${OPENAI_COMPATIBLE_API_BASE:-}"
PARAM_OPENAI_COMPATIBLE_TARGET_PORT="${OPENAI_COMPATIBLE_TARGET_PORT:-}"
PARAM_OPENAI_COMPATIBLE_EGRESS_CIDRS="${OPENAI_COMPATIBLE_EGRESS_CIDRS:-}"
PARAM_OPENAI_COMPATIBLE_CA_SECRET_NAME="${OPENAI_COMPATIBLE_CA_SECRET_NAME:-}"
PARAM_OPENAI_COMPATIBLE_API_KEY="${OPENAI_COMPATIBLE_API_KEY:-}"
# A Secret the operator creates and the gateway reads whole as environment
# variables: the SAP AI Core service key, another LiteLLM provider's
# variables, or an openai_compatible gateway's OAuth2 client credentials.
PARAM_LITELLM_ENV_SECRET_NAME="${LITELLM_ENV_SECRET_NAME:-}"
PARAM_GITOPS_ORG="${GITOPS_ORG:-${GITHUB_ORG:-}}"
PARAM_GITOPS_REPO="${GITOPS_REPO:-${GITHUB_REPO:-}}"
PARAM_GITHUB_APP_ID="${GITHUB_APP_ID:-}"
PARAM_GITHUB_PEM_PATH="${GITHUB_PEM_PATH:-}"
PARAM_KMS_KEYRING="${KMS_KEYRING:-}"
PARAM_KMS_KEY="${KMS_KEY:-}"
# Whether the operator named the minter's key ring and key (install.env, the
# environment or a flag) before resolve_shared_defaults fills in a default:
# apply_minter_name_defaults gives a new install per-install names only when
# nobody did (#3504).
#
# One exception. An install.env written before per-install names recorded the
# project-wide default names whether or not the install ever ran a minter, so
# a default name the file records never counts as given: an older install
# turning the minter on (by flag, the interview, or a GITHUB_APP_ID added to
# the file by hand) would otherwise adopt, as its own, the unlabelled default
# key another install may hold. Named by a flag, or by the environment when
# the file has no line for it (an environment rebuild), the default still
# counts; a line in the file overwrites what the shell exported.
#
# Fails closed when the default isn't known yet (a first curl | bash run, before
# install.defaults.env is on disk): a name the file records then doesn't count
# until settle_minter_names_given reads it again with the defaults loaded.
minter_name_given() {
  local value=$1 default=$2 file_records=$3
  [ -n "$value" ] || return 1
  [ "$file_records" != "true" ] && return 0
  [ -n "$default" ] && [ "$value" != "$default" ]
}
# settle_minter_names_given reads the names again once install.defaults.env is
# loaded (resolve_shared_defaults): under curl | bash from outside the checkout
# the reading below may not have had the defaults to compare with, and failed
# closed. A name it already counts stays counted.
settle_minter_names_given() {
  if [ "${PARAM_KMS_KEYRING_GIVEN:-false}" != "true" ] &&
    minter_name_given "$PARAM_KMS_KEYRING" "${DEFAULT_KMS_KEYRING:-}" "${INSTALL_ENV_RECORDS_KMS_KEYRING:-false}"; then
    PARAM_KMS_KEYRING_GIVEN="true"
  fi
  if [ "${PARAM_KMS_KEY_GIVEN:-false}" != "true" ] &&
    minter_name_given "$PARAM_KMS_KEY" "${DEFAULT_KMS_KEY:-}" "${INSTALL_ENV_RECORDS_KMS_KEY:-false}"; then
    PARAM_KMS_KEY_GIVEN="true"
  fi
}
PARAM_KMS_KEYRING_GIVEN="false"
PARAM_KMS_KEY_GIVEN="false"
if minter_name_given "$PARAM_KMS_KEYRING" "${DEFAULT_KMS_KEYRING:-}" "${INSTALL_ENV_RECORDS_KMS_KEYRING:-false}"; then
  PARAM_KMS_KEYRING_GIVEN="true"
fi
if minter_name_given "$PARAM_KMS_KEY" "${DEFAULT_KMS_KEY:-}" "${INSTALL_ENV_RECORDS_KMS_KEY:-false}"; then
  PARAM_KMS_KEY_GIVEN="true"
fi
# The minter's GSA name the same way. This file never calls common.sh's
# export_identity_names, so the flag is set here, after bootstrap_install_env
# has read install.env, for apply_minter_name_defaults to read.
if [ -n "${GITHUB_MINTER_GSA_NAME:-}" ]; then
  export GITHUB_MINTER_GSA_NAME_GIVEN="true"
else
  export GITHUB_MINTER_GSA_NAME_GIVEN="false"
fi
# And its KSA (#5282).
if [ -n "${GITHUB_MINTER_KSA_NAME:-}" ]; then
  export GITHUB_MINTER_KSA_NAME_GIVEN="true"
else
  export GITHUB_MINTER_KSA_NAME_GIVEN="false"
fi
# GitLab: the forge, a self-managed host, the Secret's name, and a FILE the
# token is read from. There is deliberately no token-value input: a value in
# argv or the environment is a value in `ps`, shell history and CI logs.
PARAM_GITOPS_FORGE="${GITOPS_FORGE:-}"
PARAM_GITOPS_HOST="${GITOPS_HOST:-}"
# The GITOPS_* spellings are the neutral names, for any forge with a token
# (GitLab, Bitbucket Cloud, Bitbucket Data Center); the GITLAB_* ones stay as
# aliases. install.env records the Secret's name as GITLAB_TOKEN_SECRET.
PARAM_GITLAB_TOKEN_SECRET="${GITLAB_TOKEN_SECRET:-${GITOPS_TOKEN_SECRET:-}}"
PARAM_GITLAB_TOKEN_FILE="${GITLAB_TOKEN_FILE:-${GITOPS_TOKEN_FILE:-}}"
# An optional FILE with a read-only GitLab token. The broker presents it only
# to clone context repositories. Like the token file, it is never recorded.
PARAM_GITLAB_READ_TOKEN_FILE="${GITLAB_READ_TOKEN_FILE:-${GITOPS_READ_TOKEN_FILE:-}}"
# Bitbucket only: the account a workspace, project or repository access token
# acts as, which the token cannot name itself (an account UUID on Cloud).
PARAM_GITOPS_IDENTITY="${GITOPS_IDENTITY:-}"
PARAM_GITOPS_RECORDED_IDENTITY="${GITOPS_IDENTITY:-}"
PARAM_GITOPS_IDENTITY_FROM_FLAG="false"
# A self-managed GitLab behind a private CA: a FILE the CA is read from, and
# the Secret it goes into, which install.env records. The file's path is
# never recorded. GITOPS_CA_FILE in the environment counts as an interview
# answer, not as the flag (see PARAM_GITOPS_CA_FILE_FROM_FLAG).
PARAM_GITOPS_CA_FILE="${GITOPS_CA_FILE:-}"
PARAM_GITOPS_CA_SECRET="${GITOPS_CA_SECRET:-}"
# Whether the CA file came from --gitops-ca-file rather than the interview: a
# flag with gitlab.com is refused, an interview answer is cleared.
PARAM_GITOPS_CA_FILE_FROM_FLAG="false"
# Whether a value came from a flag rather than install.env: a switch of forge
# by flag drops what the file recorded for the other forge, but refuses a flag
# that contradicts it.
PARAM_GITOPS_HOST_FROM_FLAG="false"
PARAM_GITHUB_APP_FROM_FLAG="false"
# Whether --gitops-token-secret named this run's Secret. On a switch between
# two forges with a token, a Secret install.env recorded holds the other
# forge's token, so only a name the run gives is kept (see
# validate_gitops_forge_flags). PARAM_GITOPS_TOKEN_MUST_REPLACE is set there
# when an interactive run must replace the token rather than keep it.
PARAM_GITLAB_TOKEN_SECRET_FROM_FLAG="false"
PARAM_GITOPS_TOKEN_MUST_REPLACE="false"
# The token Secret the recorded forge used, set on a switch between two forges
# with a token. Its read-token key is the old forge's too, so
# create_gitlab_read_token_secret removes it when this run writes none.
PARAM_GITOPS_OLD_TOKEN_SECRET=""
# The forge and host install.env records, before any flag changes them. A
# GitHub Enterprise Server host is recorded with GITOPS_FORGE=github, a
# self-managed GitLab host with GITOPS_FORGE=gitlab, so a host is kept only
# for the forge that recorded it. The GitHub App and its KMS key belong to one
# GitHub host too: validate_github_forge_flags refuses a change of host that
# keeps the recorded App or key (INSTALL_ENV_RECORDS_GITHUB_APP).
PARAM_GITOPS_RECORDED_FORGE="${GITOPS_FORGE:-}"
PARAM_GITOPS_RECORDED_HOST="${GITOPS_HOST:-}"
# The token Secret and the repository install.env records, read once here:
# validate_gitops_forge_flags runs more than once, and the interview can
# change both values between the runs.
PARAM_GITOPS_RECORDED_TOKEN_SECRET="${GITLAB_TOKEN_SECRET:-}"
PARAM_GITOPS_RECORDED_CA_SECRET="${GITOPS_CA_SECRET:-}"
PARAM_GITOPS_RECORDED_REPO="${GITOPS_REPO:-}"
# A forge switch that an earlier run started and did not finish: it recorded
# the new forge, but stopped before it stored the new forge's token. The old
# forge and its Secret stay in install.env (GITOPS_SWITCH_FROM_FORGE and
# GITOPS_SWITCH_FROM_SECRET) until the token steps succeed, so this run treats
# the switch as live. PARAM_GITOPS_SWITCH_FROM is the forge this run switches
# from, set by validate_gitops_forge_flags.
PARAM_GITOPS_PENDING_FROM_FORGE="${GITOPS_SWITCH_FROM_FORGE:-}"
PARAM_GITOPS_PENDING_FROM_SECRET="${GITOPS_SWITCH_FROM_SECRET:-}"
PARAM_GITOPS_SWITCH_FROM=""
PARAM_GITOPS_REPO_FROM_FLAG="false"
PARAM_RECORDED_KMS_KEYRING="${KMS_KEYRING:-}"
PARAM_RECORDED_KMS_KEY="${KMS_KEY:-}"
# The App ID install.env records, for the same check: a move of GitHub host
# needs another App ID, given by --github-app-id (PARAM_GITHUB_APP_ID_FROM_FLAG,
# which --github-pem-path does not set).
PARAM_RECORDED_GITHUB_APP_ID="${GITHUB_APP_ID:-}"
# The private key path install.env records, and whether --github-pem-path gave
# this run's: on a move of GitHub host the recorded path is the old App's key.
# Only a path the file records (INSTALL_ENV_RECORDS_GITHUB_PEM_PATH): a path
# exported in the shell is this run's.
PARAM_RECORDED_GITHUB_PEM_PATH=""
if [ "${INSTALL_ENV_RECORDS_GITHUB_PEM_PATH:-false}" = "true" ]; then
  PARAM_RECORDED_GITHUB_PEM_PATH="${GITHUB_PEM_PATH:-}"
fi
PARAM_GITHUB_PEM_PATH_FROM_FLAG="false"
# Left empty where installer_common.sh owns the default, the way
# PARAM_MODEL_PROVIDER above is: resolve_shared_defaults fills them in once the
# helpers are sourced, so no default is spelled twice.
PARAM_PERMISSION_SET="${PLATFORM_AGENT_PERMISSION_SET:-}"
PARAM_CUSTOM_ROLES="${PLATFORM_AGENT_CUSTOM_ROLES:-}"
# The multi-project scope (spec.scope): empty means the management project
# alone, so there is no default to resolve.
PARAM_SCOPE_PROJECTS="${SCOPE_PROJECTS:-}"
PARAM_SCOPE_FOLDERS="${SCOPE_FOLDERS:-}"
PARAM_SCOPE_ORGANIZATIONS="${SCOPE_ORGANIZATIONS:-}"
PARAM_SCOPE_SHARED_VPC_HOSTS="${SCOPE_SHARED_VPC_HOSTS:-}"
PARAM_SCOPE_METRICS_SCOPES="${SCOPE_METRICS_SCOPES:-}"
# Empty means the CRD's default cap (100); a value is spec.scope.maxProjects.
PARAM_SCOPE_MAX_PROJECTS="${SCOPE_MAX_PROJECTS:-}"
PARAM_SCOPE_EXCLUDE_PROJECTS="${SCOPE_EXCLUDE_PROJECTS:-}"
PARAM_SCOPE_EXCLUDE_CLUSTERS="${SCOPE_EXCLUDE_CLUSTERS:-}"
# Whether a --scope-* flag was typed: the Day-2 menu reads the keys from
# install.env alone and refuses a flag it would otherwise validate and drop.
SCOPE_FLAG_PASSED="false"
# Empty means "not chosen", like PARAM_MODEL_PROVIDER above; resolve_shared_defaults
# fills in install.defaults.env's answer once the helpers are sourced.
PARAM_ENABLE_PUBSUB_PLATFORM="${ENABLE_PUBSUB_PLATFORM:-}"
PARAM_ENABLE_STOCKOUT_INVESTIGATOR="${ENABLE_STOCKOUT_INVESTIGATOR:-}"
SHELL_ENABLE_STOCKOUT_INVESTIGATOR="${ENABLE_STOCKOUT_INVESTIGATOR:-}"
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED="false"
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_SET="false"
PARAM_ENABLE_STOCKOUT_INVESTIGATOR_INTERACTIVE="false"
STOCKOUT_DRIFT_WARNED_IN_BOOTSTRAP="false"
if [ -n "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR}" ]; then
  PARAM_ENABLE_STOCKOUT_INVESTIGATOR_SET="true"
fi
# Not filled by resolve_shared_defaults, and PARAM_ENABLE_GKE_BACKUP_PLAN below
# is the pattern: warn_flag_beats_unrecorded_file_value reads an empty PARAM as
# "nobody chose", and that is the only thing that keeps the destroyed-ingress
# warning off every install over a file predating this key. Filling it and
# recovering the distinction with a separate "was it typed" marker reads the
# flag alone, so an exported ENABLE_DRIFT_DETECTOR -- a documented route, above
# install.env in precedence when the file does not name the key -- would
# provision the ingress with no warning that the next upgrade.sh destroys it.
# main() therefore exports this one conditionally, as it does the backup plan.
PARAM_ENABLE_DRIFT_DETECTOR="${ENABLE_DRIFT_DETECTOR:-}"
# The same value again, under a name nothing downstream writes. That
# conditional export in main() overwrites ENABLE_DRIFT_DETECTOR with the
# chosen value, and it runs before bootstrap_install_env_file, so by the time
# the warning below asks "does this shell ask for the detector", the answer it
# would read back is this run's own flag. `--enable-drift-detector=false` in a
# shell exporting true would then look like nobody had asked for it, the
# warning would stay silent, and the next run from that shell -- seeding
# PARAM from the export again -- would provision the ingress the operator
# thought they had just declined. This line is the last moment the shell's
# answer and the run's answer are distinguishable.
SHELL_ENABLE_DRIFT_DETECTOR="${ENABLE_DRIFT_DETECTOR:-}"
PARAM_ENABLE_GKE_BACKUP_PLAN="${ENABLE_GKE_BACKUP_PLAN:-}"
PARAM_DISALLOW_SECRETS_READ="${DISALLOW_SECRETS_READ:-}"
# Set-ness, never ${VAR:-...}: `--enable-gvisor=` with no value sets this to the empty
# string, and that has to survive to the validator in main rather than being
# silently read back as the default. The default itself comes from
# install.defaults.env, sourced above — and again through
# resolve_shared_defaults for the curl | bash case, where there was no checkout
# to read it from yet.
#
# Leaving PARAM_ENABLE_GVISOR *unset* when neither name is set is what makes
# that second route work. Assigning the empty string here would be
# indistinguishable from `--enable-gvisor=`: under curl | bash there is no
# install.defaults.env beside the script, so DEFAULT_ENABLE_GVISOR is unset at
# this point, and resolve_shared_defaults' own ${PARAM_ENABLE_GVISOR-...} would
# see a variable already set and leave it empty for the validator to reject.
if [ -n "${ENABLE_GVISOR+x}" ]; then
  PARAM_ENABLE_GVISOR="$ENABLE_GVISOR"
elif [ -n "${DEFAULT_ENABLE_GVISOR+x}" ]; then
  PARAM_ENABLE_GVISOR="$DEFAULT_ENABLE_GVISOR"
fi
# HERMES_DASHBOARD_ENABLED as well as ENABLE_WEBUI: the flag is spelled
# --enable-hermes-dashboard and the install records the setting under the Hermes name, so
# a file written from a previous install carries the second spelling and only
# the second. The same asymmetry applies to MEMORY / MEMORY_PROVIDER below and
# to GOOGLE_CHAT_ENABLED below.
PARAM_ENABLE_WEBUI="${ENABLE_WEBUI:-${HERMES_DASHBOARD_ENABLED:-}}"
# WEB_CONSOLE_ENABLED is both the input and the recorded spelling.
PARAM_ENABLE_WEB_CONSOLE="${WEB_CONSOLE_ENABLED:-}"
# MEMORY is the input spelling (file | hindsight | off). MEMORY_PROVIDER is what
# the install records, so translate it back when that is all there is.
memory_mode_from_provider() {
  case "${1:-}" in
    kube_agents_memory) echo "hindsight" ;;
    none) echo "off" ;;
    multiuser_memory) echo "file" ;;
    *) echo "" ;;
  esac
}
PARAM_MEMORY="${MEMORY:-$(memory_mode_from_provider "${MEMORY_PROVIDER:-}")}"
PARAM_MEMORY_EXPLICIT="false"
if [ -n "$PARAM_MEMORY" ]; then
  PARAM_MEMORY_EXPLICIT="true"
fi
PARAM_ALLOWED_USERS="${ALLOWED_USERS:-}"
PARAM_IMAGE_TAG="${IMAGE_TAG:-}"
PARAM_MIGRATE_NODE_POOLS="${MIGRATE_NODE_POOLS:-}"
PARAM_MIGRATE_NODE_POOLS_PASSED="false"
PARAM_ENABLE_NETWORK_POLICY="${ENABLE_NETWORK_POLICY:-}"
PARAM_ENABLE_NETWORK_POLICY_PASSED="false"
PARAM_ACCEPT_NO_NETWORK_POLICY="${ACCEPT_NO_NETWORK_POLICY:-}"
PARAM_ACCEPT_NO_NETWORK_POLICY_PASSED="false"
PARAM_ALLOW_UNVERIFIED_SOURCE="${ALLOW_UNVERIFIED_SOURCE:-false}"
# "<repo_dir>@<ref>" already checked by verify_local_source_ref, so the pre-flight
# check and the one at the workspace step do not report the same verdict twice.
SOURCE_REF_VERIFIED=""
PARAM_REGISTRY_PREFIX="${REGISTRY_PREFIX:-}"
# Empty means "leave the third-party images on their upstream registries", the
# supported default. Unlike REGISTRY_PREFIX this has no fallback in common.sh,
# because widening REGISTRY_PREFIX to cover images its mirror was never given is
# exactly the failure third_party_registry_prefix() exists to avoid.
PARAM_THIRD_PARTY_REGISTRY_PREFIX="${THIRD_PARTY_REGISTRY_PREFIX:-}"
# Seeded from GOOGLE_CHAT_ENABLED so Google Chat inherits the way Slack does.
# The chat gate reads SLACK_ENABLED out of the loaded configuration; without
# this seed PARAM_ENABLE_GOOGLE_CHAT would come from the flag alone, and a
# re-run that did not repeat --enable-google-chat would regenerate
# google_chat_enabled = false and plan the Pub/Sub topic and subscription away.
PARAM_ENABLE_GOOGLE_CHAT="${GOOGLE_CHAT_ENABLED:-}"
PARAM_CHAT_PROJECT_ID="${CHAT_PROJECT_ID:-}"
PARAM_CHAT_MANAGE_PROJECT="${CHAT_MANAGE_PROJECT:-}"
PARAM_CHAT_TOPIC_NAME="${CHAT_TOPIC_NAME:-}"
PARAM_CHAT_SUB_NAME="${CHAT_SUB_NAME:-}"
CLI_CHAT_SUB_NAME=""
PARAM_GOOGLE_CHAT_MODE="${GOOGLE_CHAT_MODE:-}"
PARAM_GOOGLE_CHAT_HOME_CHANNEL="${GOOGLE_CHAT_HOME_CHANNEL:-}"
PARAM_GOOGLE_CHAT_HOME_CHANNEL_POLICY="${GOOGLE_CHAT_HOME_CHANNEL_POLICY:-}"
PARAM_MODEL_DEFAULT_NAME="${MODEL_DEFAULT_NAME:-}"
# Whether --model-default-name was typed: a switch to openai_compatible does not
# carry over a model install.env pinned for another provider.
PARAM_MODEL_DEFAULT_NAME_PASSED="false"
# The interview answer that clears a recorded optional openai_compatible value.
readonly OPENAI_COMPATIBLE_CLEAR_ANSWER="-"
# Empty takes DEFAULT_MODEL_MAX_TOKENS (0, no budget) in the tfvars generator,
# as an empty MODEL_DEFAULT_NAME takes the provider's default model.
PARAM_MODEL_MAX_TOKENS="${MODEL_MAX_TOKENS:-}"
# Empty takes the DEFAULT_LITELLM_REDACTION_* values in the tfvars generator.
# The rules have no flag and are read from LITELLM_REDACTION_RULES directly.
PARAM_LITELLM_REDACTION_ENABLED="${LITELLM_REDACTION_ENABLED:-}"
PARAM_LITELLM_REDACTION_IP_ACTION="${LITELLM_REDACTION_IP_ACTION:-}"
PARAM_LITELLM_REDACTION_IP_ALLOW_CIDRS="${LITELLM_REDACTION_IP_ALLOW_CIDRS:-}"
# Empty takes the SCOPED_SA_POOL_* defaults in installer_common.sh: the pool
# disarmed, the cap the module's own.
PARAM_SCOPED_SA_POOL_ENABLED="${SCOPED_SA_POOL_ENABLED:-}"
PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS="${SCOPED_SA_POOL_MAX_ACCOUNTS:-}"
PARAM_USER_PROFILE_ENABLED="${USER_PROFILE_ENABLED:-}"
# Slack, seeded from the loaded configuration exactly as Google Chat is above,
# and for the same reason: the chat interview reads these rather than the
# SLACK_* variables directly, so a --slack-* flag and an install.env key reach
# it by one route, and a re-run that repeats no flag keeps what the last
# install recorded rather than clearing it.
PARAM_ENABLE_SLACK="${SLACK_ENABLED:-}"
PARAM_SLACK_BOT_TOKEN="${SLACK_BOT_TOKEN:-}"
PARAM_SLACK_APP_TOKEN="${SLACK_APP_TOKEN:-}"
PARAM_SLACK_ALLOWED_USERS="${SLACK_ALLOWED_USERS:-}"
PARAM_SLACK_HOME_CHANNEL="${SLACK_HOME_CHANNEL:-}"
PARAM_SLACK_HOME_CHANNEL_NAME="${SLACK_HOME_CHANNEL_NAME:-}"
PARAM_SLACK_HOME_CHANNEL_POLICY="${SLACK_HOME_CHANNEL_POLICY:-}"
# bootstrap_install_env clears NAMESPACE before reading
# install.env, so this seeds from the file alone; --agent-namespace is the
# other way in.
PARAM_AGENT_NAMESPACE="${NAMESPACE:-}"
PARAM_PLATFORM_AGENT_SIZING_PROFILE="${PLATFORM_AGENT_SIZING_PROFILE:-}"
PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="false"

show_help() {
  cat << EOF
🤖 kube-agents Zero-Friction Installer

Usage:
  ./install.sh [FLAGS]

Flags for AI Agents & Automation:
  -y, --yes, --non-interactive  Run in non-interactive mode (use flags/defaults)
  --generate-only               Generate install.env and terraform.tfvars, run
                                pre-apply checks, print lifecycle commands, and
                                exit without applying
  --dry-run                     Validate prerequisites & output config/plan without creating resources
  --gcp-project-id=ID           Target GCP Project ID
  --gcp-region=REGION           Target GCP Region (default: install.defaults.env
                                DEFAULT_REGION, currently us-central1)
  --gke-cluster-name=NAME       GKE Cluster Name (default: DEFAULT_CLUSTER_NAME,
                                currently platform-agent-host)
  --gke-cluster-mode=MODE       Shape of a cluster this run creates: autopilot | standard
                                (default: DEFAULT_CLUSTER_MODE, currently autopilot).
                                Autopilot clusters are regional. Passing this flag with
                                autopilot and a zonal --gcp-region is an error; leaving it
                                unset at a zonal --gcp-region builds Standard instead.
                                Ignored when installing onto a cluster that already
                                exists — its live shape wins.
  --agent-namespace=NAMESPACE   Kubernetes namespace the release installs into
                                (default: DEFAULT_NAMESPACE, currently kubeagents-system).
                                The chart wires the agent's model-gateway endpoint to this
                                namespace, so changing it is for CI and second installs
  --sizing-profile=PROFILE      PlatformAgent spec.deployment.sizingProfile preset:
                                auto | small | medium | fleet (default: auto, which
                                promotes as the fleet grows when namespace quota
                                allows)
  --model-provider=PROVIDER     Model provider: gemini | vertex_ai | anthropic | openai |
                                openai_compatible (a server speaking the OpenAI chat
                                completions API: vLLM, TGI, an internal gateway) |
                                sap (SAP AI Core) | any other LiteLLM provider slug, with
                                --model-default-name and --litellm-env-secret
                                (default: DEFAULT_MODEL_PROVIDER, currently gemini)
  --model-default-name=NAME     Default model name for the provider
  --model-max-tokens=N          Output tokens the gateway asks the provider for on a
                                request that names none, for a self-hosted backend
                                whose prompt and output share one window
                                (default: DEFAULT_MODEL_MAX_TOKENS, currently 0:
                                no max_tokens is rendered)
  --litellm-redaction[=BOOL]    Redact every request body the gateway forwards to the
                                provider: credentials, IP literals if an IP action is
                                set, and the rules in LITELLM_REDACTION_RULES
                                (install.env only)
                                (default: unset, the chart's default, which is on)
  --litellm-redaction-ip-action=ACTION
                                What redaction does with IP literals: pseudonym | mask | off
                                (default: unset, which leaves them alone, or pseudonym
                                when redaction is set true explicitly)
  --litellm-redaction-ip-allow-cidrs=LIST
                                Comma- or space-separated networks, in CIDR form, whose
                                addresses the model still sees
  --vertex-project-id=ID        GCP project serving Vertex AI models (default: --gcp-project-id)
  --vertex-location=LOCATION    Vertex AI serving location, a region or "global"
                                (default: DEFAULT_VERTEX_LOCATION, currently global)
  --vertex-manage-serving-project=BOOL
                                Whether the install enables the Vertex AI API in
                                --vertex-project-id and grants the gateway's service
                                account roles/aiplatform.user there. Pass false when
                                that project is one you cannot administer, and enable
                                the API and make the grant by hand
                                (default: DEFAULT_VERTEX_MANAGE_SERVING_PROJECT, currently true)
  --gemini-api-key=KEY          Gemini API Key
  --openai-api-key=KEY          OpenAI API Key
  --anthropic-api-key=KEY       Anthropic API Key
  --openai-compatible-api-base=URL
                                openai_compatible only: the server's base URL including
                                /v1. Required, as is --model-default-name: no defaults
  --openai-compatible-target-port=N
                                openai_compatible only: the server pod's port, required
                                when the URL names an in-cluster Service (<svc>,
                                <svc>.<namespace>.svc, <svc>.<namespace>.svc.cluster.local);
                                the gateway's NetworkPolicy matches it, not the Service port
  --openai-compatible-egress-cidrs=LIST
                                openai_compatible only: comma-separated private ranges the
                                server is reached at, required when the URL is not an
                                in-cluster Service, unless it is a public endpoint on 443
  --openai-compatible-ca-secret-name=NAME
                                openai_compatible only: Secret in the agent's namespace
                                holding the PEM CA that signs the server's certificate,
                                under the key ca.crt; trusted for this server only
  --openai-compatible-api-key=KEY
                                openai_compatible only: the server's API key (optional)
  --litellm-env-secret=NAME     Secret in the agent's namespace the gateway reads whole as
                                environment variables; you create it, the install only
                                names it. Carries the SAP AI Core service key for
                                --model-provider=sap (AICORE_SERVICE_KEY,
                                AICORE_RESOURCE_GROUP), another LiteLLM provider's
                                variables (any slug with --model-default-name), the
                                OAuth2 client credentials of an openai_compatible gateway
                                (OPENAI_COMPATIBLE_OAUTH_TOKEN_URL, _CLIENT_ID, _CLIENT_SECRET),
                                or a custom Vertex AI endpoint host for
                                --model-provider=vertex_ai (VERTEXAI_API_BASE)
  --gitops-org=ORG              GitHub organization of the GitOps repo (GitHub only)
  --gitops-repo=REPO            GitOps IaC repository: on GitHub its name (default:
                                DEFAULT_GITOPS_REPO, currently gke-fleet-iac); on GitLab the
                                project's full path; on Bitbucket workspace/repo-slug (Cloud) or
                                PROJECTKEY/repo-slug (Data Center), or the repository's URL
                                (required, no default, for GitLab and Bitbucket)
  --gitops-forge=FORGE          Forge holding the GitOps repo: github, gitlab, bitbucket (Bitbucket
                                Cloud) or bitbucket-datacenter (default: github). For gitlab,
                                --gitops-repo is the project's full path (group/subgroup/project);
                                for bitbucket, workspace/repo-slug; for bitbucket-datacenter,
                                PROJECTKEY/repo-slug. --gitops-org is not used for these
  --gitops-host=HOST            The forge's hostname. With github: a GitHub Enterprise Server
                                hostname (default: github.com). --gitops-org and --gitops-repo
                                are then on that host, and the GitHub App must be created
                                there. github.com itself switches a recorded GitHub
                                Enterprise Server install back to github.com. A host under
                                github.com, githubusercontent.com, ghe.com or another
                                domain that GitHub operates is refused. With gitlab: a
                                self-managed GitLab hostname (default: gitlab.com). With
                                bitbucket: not needed (bitbucket.org only). With
                                bitbucket-datacenter: required, the instance's hostname; the
                                instance must serve at the root path on port 443
  --gitops-token-file=PATH      File holding the forge's access token: GitLab (scopes: api,
                                write_repository), Bitbucket Cloud (an API token with scopes, or an
                                access token), or Bitbucket Data Center (a project HTTP access
                                token with Repository write); read into the Kubernetes Secret
                                after the apply and never stored. Without it the installer
                                prompts, or, non-interactively, leaves the Secret for you to
                                create. Alias: --gitlab-token-file
  --gitops-token-secret=NAME    Kubernetes Secret holding the token (default: gitlab-forge-token
                                for gitlab, bitbucket-forge-token for Bitbucket).
                                Alias: --gitlab-token-secret
  --gitops-identity=ID          Bitbucket only: the account an access token acts as. On
                                bitbucket, the account UUID; needed for a workspace, project
                                or repository access token, not for an API token. On
                                bitbucket-datacenter, rarely needed: the login is read from
                                the X-AUSERNAME response header
  --gitops-ca-file=PATH         PEM CA that signed the certificate of a self-managed GitLab, a
                                Bitbucket Data Center or a GitHub Enterprise Server (a private
                                CA); needs --gitops-host. Read after the apply into Secret
                                gitlab-forge-ca (GitLab), bitbucket-forge-ca (Bitbucket Data
                                Center) or github-forge-ca (GitHub Enterprise Server). The credential
                                broker trusts it for that host only. On GitHub Enterprise
                                Server the token minter trusts it too, for all of its calls,
                                and the installer restarts the minter so it reads the CA
  --github-app-id=ID            Numeric GitHub App ID for GitOps token minter
  --github-pem-path=PATH        Local path to downloaded GitHub App private key (.pem)
  --kms-keyring=KEYRING         Cloud KMS Keyring Name for token minter (default on a new install:
                                <cluster>-minter-keyring; an install with a minter keeps its own)
  --kms-key=KEY                 Cloud KMS Key Name for token minter (default on a new install:
                                <cluster>-minter-key; an install with a minter keeps its own)
  --permission-set=SET          Agent GCP IAM permission set: read-only | custom
                                (default: DEFAULT_PERMISSION_SET, currently read-only)
  --custom-roles=ROLES          Roles for --permission-set=custom (space- or comma-separated)
  --scope-projects=IDS          GCP projects beyond the install's whose GKE clusters get a
                                Cluster Agent (space- or comma-separated); the agent's
                                service account is granted the read roles in each
  --scope-folders=IDS           Numeric GCP folder IDs; every project beneath, at any depth,
                                is in scope, the read roles and roles/cloudasset.viewer are
                                bound on the folder, and the Cloud Asset API is enabled
  --scope-organizations=IDS     Numeric GCP organisation IDs, bound the same way (wide;
                                prefer folders)
  --scope-shared-vpc-hosts=IDS  Shared VPC host project IDs; every attached service project
                                is in scope, resolved when Terraform plans and granted the
                                read roles (and roles/compute.viewer in the host, for the lookup)
  --scope-metrics-scopes=IDS    Metrics Scope scoping-project IDs; every project the scope
                                monitors is in scope, resolved and granted the same way
  --scope-max-projects=N        The most projects the reconcile lists per run, the management
                                project included (spec.scope.maxProjects; 1 to 5000, 100 when
                                unset); a project past it reads over-cap
  --scope-exclude-projects=IDS  Project IDs or shell-style globs (*-sandbox) to leave
                                unmanaged
  --scope-exclude-clusters=TRIPLES
                                Clusters to leave unmanaged and out of fleet answers and
                                the per-cluster audits, each as
                                project/location/cluster
  --scoped-sa-pool-enabled[=BOOL]
                                Arm the scoped service account pool: one reader service
                                account per project in scope, which the credential broker
                                selects from and refuses a cluster outside of. Members hold
                                no IAM grant yet, so leave it off (default: false)
  --scoped-sa-pool-max-accounts=N
                                The most pool accounts the plan may create in the install's
                                project: set it to the service-account quota headroom the
                                project has free (default: the module's 100, GCP's default
                                quota, which the agent's own accounts already share)
  --enable-gvisor[=true|false]  Enable GKE Sandbox (gVisor) runtime isolation
                                (default: DEFAULT_ENABLE_GVISOR, currently true)
  --enable-hermes-dashboard[=true|false]
                                Enable Hermes Web UI port 9119 dashboard
                                (default: DEFAULT_ENABLE_WEBUI, currently false)
  --enable-web-console[=true|false]
                                Deploy the in-cluster web console, a browser chat
                                page for the agent reached by kubectl port-forward.
                                To also reach it through your ingress gateway, set
                                the Helm value webConsole.gateway in
                                TF_VAR_extra_helm_values in install.env.
                                Requires NetworkPolicy enforcement on the cluster
                                (cannot be combined with --accept-no-network-policy)
                                (default: DEFAULT_ENABLE_WEB_CONSOLE, currently false)
  --enable-gke-backup-plan[=true|false]
                                Provision a GKE Backup Plan for the cluster
                                (default: DEFAULT_ENABLE_GKE_BACKUP_PLAN, currently false)
  --disallow-secrets-read[=true|false]
                                Omit core secrets (get, list, watch) from the reader
                                ClusterRole (kubeagents:minimal:<ns>:<name>); when unset,
                                new installs omit secrets and existing installs keep
                                their current ClusterRole permissions
  --user-profile-enabled=BOOL   Enable user profile persona extensions
                                (default: DEFAULT_USER_PROFILE_ENABLED,
                                currently false)
  --memory=MODE                 Long-term agent memory: file | hindsight | off
                                (default: DEFAULT_MEMORY, currently file)
                                  file      SMALL / PERSONAL deployments, and the default —
                                            it is what every install got before the searchable
                                            store existed, so an upgrade that says nothing
                                            keeps the store it already has. Per-user Markdown
                                            files inside the pod (multiuser_memory). No extra
                                            services, but the whole store is loaded into the
                                            model's context every turn, so it stops scaling
                                            once there is more than a few pages of it.
                                  hindsight ENTERPRISE deployments. Searchable, ranked recall
                                            that stays affordable as the store grows
                                            (kube_agents_memory). Deploys the Hindsight API
                                            and a Postgres database into the cluster.
                                  off       nothing is retained between sessions. No memory
                                            provider, and no database to run.
  --image-tag=TAG               Validated immutable release tag or full commit SHA.
                                Developer and CI/CD testing only; end users should use
                                official release installations where image tags are baked in
                                (default: inferred from baked release, release bundle, or local HEAD)
  --registry-prefix=PATH        Container registry path without a URL scheme, for the images
                                this project builds (operator, agent, credential proxy, replay
                                proxy)
  --third-party-registry-prefix=PATH
                                Registry path holding the mirrored third-party images
                                (LiteLLM, fluent-bit, the NATS bus,
                                Hindsight).
                                Unset, they stay on their upstream registries --
                                --registry-prefix deliberately does not cover them.
                                See 'make mirror-images'
  --allow-unverified-source     Provision from a dirty or mismatched checkout (local script edits
                                are applied even though the deployed image was built elsewhere)
  --enable-google-chat[=true|false]
                                Enable Google Chat integration
  --enable-slack[=true|false]   Enable the Slack socket-mode relay. Non-interactively
                                this requires --slack-bot-token and --slack-app-token.
                                Against an existing install.env, --enable-slack,
                                --enable-google-chat, --google-chat and the
                                --slack-*, --google-chat-allowed-users,
                                --google-chat-home-channel,
                                --google-chat-home-channel-policy, --google-chat-mode and
                                --chat-topic-name flags must agree with the key the file
                                assigns (a disagreement is refused: edit the key); a key
                                the file lacks is recorded there, tokens excepted
  --enable-pubsub-platform[=true|false]
                                Enable Pub/Sub platform adapter AgentPlugin (default: false)
  --enable-stockout-investigator[=true|false]
                                Enable GKE Stockout Investigator AgentPlugin (interactive installs
                                ask, defaulting to yes when a chat home channel is configured;
                                non-interactive default: false)
  --enable-drift-detector[=true|false]
                                Report cluster changes made outside git. Exports this
                                project's GKE audit log to Pub/Sub and starts the
                                detector that reads it (default: true)
  --google-chat-allowed-users=EMAILS
                                Comma-separated user emails allowed to talk to the
                                agent over Google Chat. Empty allows all users
  --chat-project-id=ID          GCP project hosting the Google Workspace Chat app and
                                its Pub/Sub topic and subscription (default: empty,
                                uses --gcp-project-id)
  --chat-manage-project=BOOL    Whether the install enables the Chat, Workspace Add-ons
                                and Pub/Sub APIs and creates the topic, subscription,
                                dedicated Chat service account and IAM bindings in
                                --chat-project-id. Pass false when that project is one
                                you cannot administer, and provision them by hand
                                (default: DEFAULT_CHAT_MANAGE_PROJECT, currently true)
  --chat-topic-name=TOPIC       Pub/Sub topic name for Google Chat
                                (default: DEFAULT_CHAT_TOPIC_NAME,
                                currently platform-agent-chat-events)
  --chat-sub-name=SUB           Pub/Sub subscription name for Google Chat
                                (default: derived as <topic>-sub when --chat-topic-name
                                is custom; DEFAULT_CHAT_SUB_NAME on default topic)
  --google-chat-mode=MODE       Google Chat output mode: default | debug
                                (default: DEFAULT_GOOGLE_CHAT_MODE, currently default)
  --google-chat-home-channel=SPACE_ID
                                Google Chat space ID for unsolicited alerts/messages (e.g. spaces/AAAA...)
  --google-chat-home-channel-policy=POLICY
                                auto (the default, also empty) or manual: sets
                                spec.integration.googleChat.homeChannelPolicy on the
                                PlatformAgent; the CRD reference describes the field
  --slack-bot-token=TOKEN       One workspace's Slack bot token (xoxb-...). The A2A
                                gateway serves one workspace, with or without Google
                                Chat: a comma-separated list is refused
  --slack-app-token=TOKEN       Slack socket-mode app-level token (xapp-...)
  --slack-allowed-users=USERS   Comma-separated Slack member IDs (e.g. U0123ABCD; not
                                emails) allowed to talk to the agent. Empty allows
                                every workspace member
  --slack-home-channel=CHANNEL  Slack channel ID for unsolicited alerts/messages (e.g. C01234567)
  --slack-home-channel-name=NAME
                                Display name of that channel (e.g. #gke-alerts)
  --slack-home-channel-policy=POLICY
                                auto (the default, also empty) or manual: sets
                                spec.integration.slack.homeChannelPolicy on the PlatformAgent;
                                the CRD reference describes the field
  --migrate-node-pools          Authorize migrating an existing cluster's legacy node pools to
                                GKE_METADATA. Recreates those nodes and restarts every workload on
                                them, kube-agents' or not. Without it a cluster with legacy pools is
                                refused unchanged (REFUSED_MISSING_NODE_POOL_MIGRATION); there is no
                                install without Workload Identity. The cluster's owner decides this.
  --enable-network-policy       Authorize enabling the legacy Calico NetworkPolicy addon and
                                enforcement on an existing GKE Standard cluster that has neither it
                                nor Dataplane V2. May recreate nodes and restart workloads. One of
                                two answers for such a cluster (or the only answer when
                                --enable-web-console is on); the other is below, and without
                                either the cluster is refused unchanged (REFUSED_MISSING_NETWORK_POLICY).
                                The cluster's owner decides this.
  --accept-no-network-policy    Install onto such a cluster without modifying it (unavailable when
                                --enable-web-console / WEB_CONSOLE_ENABLED=true is enabled, as the
                                web console requires NetworkPolicy enforcement). Every NetworkPolicy
                                kube-agents ships is then inert, including the ones that confine the
                                agent's shell sandbox; the choice is recorded in the install report
                                and on the PlatformAgent. Mutually exclusive with the flag above.
  --menu, --config              Launch interactive Day-2 Control Panel Menu (raspi-config style)
  -h, --help, -?                Show this help message

Configuration file:
  install.env beside this script (override with KUBE_AGENTS_INSTALL_ENV) is
  loaded first, and a flag beats it. It is sourced with 'set -a', so a key it
  carries also beats an exported variable of the same name -- a flag is what
  overrides a recorded value for one run, except the chat flags, which must
  agree with it (see --enable-slack). Start from install.env.example.
  Anything it sets is inherited by later runs, so a re-run that omits a flag
  keeps the value rather than reverting it to the default above.
EOF
}

# The value an --enable-* flag carries: `--flag` is true, `--flag=VALUE` is
# VALUE. The empty string of `--enable-gvisor=` is preserved rather than read
# back as true, because main's validator has to see it and reject it -- the
# invariant PARAM_ENABLE_GVISOR's set-ness dance above exists to protect.
#
# Defined here and not in scripts/installer/installer_common.sh, where shared
# installer code belongs: parse_args is the first statement of main(), the
# workspace step that sources installer_common.sh has not run by then, and
# under `curl … | bash` there is no checkout to source it from at all. Nothing
# duplicates it -- install.sh is the only front door with --enable-* toggles.
flag_bool_value() {
  case "${1:-}" in
    *=*) printf '%s' "${1#*=}" ;;
    *) printf 'true' ;;
  esac
}

is_truthy() {
  local val="${1:-}"
  val="${val//[[:space:]]/}"
  case "$val" in
    [Tt][Rr][Uu][Ee] | [Yy][Ee][Ss] | [Yy] | 1 | [Oo][Nn]) return 0 ;;
    *) return 1 ;;
  esac
}

# Rejects a toggle value that is neither true nor false, naming the flag that
# carried it. Called from parse_args, on what the caller actually typed, and
# never on a PARAM_* that install.env or the environment seeded: those are read
# through is_truthy, which takes True/yes/y/1/on, and the documentation tells
# operators to hand-write that file. Judging a seeded value here would abort a
# re-run over a spelling the rest of the pipeline accepts, naming a flag the
# operator never passed.
#
# Empty is rejected rather than waved through as "nobody chose". Only the `=`
# form can produce it -- the bare flag yields "true" -- so it is always
# something a caller typed, and it cannot mean "leave the setting alone":
# PARAM_ENABLE_SLACK and PARAM_ENABLE_GOOGLE_CHAT are seeded from install.env
# precisely so a re-run that says nothing keeps the integration on, and an empty
# assignment discards that seed. `${PARAM_ENABLE_SLACK:-$DEFAULT_SLACK_ENABLED}`
# then falls back to the default rather than to the recorded value, so
# `--enable-slack=` out of a wrapper expanding an unset variable would remove a
# working relay in silence.
#
# Lives beside flag_bool_value for the same reason that one is not in
# scripts/installer/installer_common.sh.
validate_bool_flag_value() {
  local flag="$1" value="${2:-}"
  if [ -z "$value" ]; then
    print_error "${flag}= was given an empty value."
    print_info "Pass ${flag} on its own, or ${flag}=true, or ${flag}=false."
    exit 1
  fi
  if [[ ! "$value" =~ ^(true|false)$ ]]; then
    print_error "${flag} must be either true or false."
    exit 1
  fi
}

# The two chat flags with a default, given nothing. resolve_shared_defaults
# turns an empty value into the default, so over an install.env recording
# another topic or Chat mode the refusal in check_flag_against_install_env would
# name a value nobody typed and tell the operator to adopt it, and with no file
# the run would apply the default where a wrapper meant to pass something.
# Refused, like an empty toggle. A blank value (whitespace only) counts as
# empty: resolve_shared_defaults would keep it, and a blank topic would be held
# to the file or recorded into it.
require_defaulted_flag_value() {
  local flag="$1" value="${2:-}"
  [ -z "${value//[[:space:]]/}" ] || return 0
  print_error "${flag}= was given an empty value."
  print_info "Pass ${flag} with a value, or leave it out to take the one install.env records (or the default)."
  exit 1
}

# A scope flag given nothing cannot mean "leave the recorded scope alone" (the
# flag is what overrides the file for one run) and must not mean "drop every
# project" in silence: applied, an empty --scope-projects= would revoke the
# scoped projects' roles and retire their profiles while install.env still
# named them, and the next upgrade would add them back. Refused, like an empty
# toggle; the file is where a scope is emptied on purpose. The two gateway
# redaction value flags take the same check: empty, they would replace the
# recorded IP action or allowlist for one run without a word.
require_scope_flag_value() {
  local flag="$1" value="${2:-}" key
  # A value that is nothing but separators (`,`, a space) renders the same
  # empty list an empty value does, so it is refused the same way.
  [[ "$value" == *[![:space:],]* ]] && return 0
  case "$flag" in
    --scope-projects) key="SCOPE_PROJECTS" ;;
    --scope-folders) key="SCOPE_FOLDERS" ;;
    --scope-organizations) key="SCOPE_ORGANIZATIONS" ;;
    --scope-shared-vpc-hosts) key="SCOPE_SHARED_VPC_HOSTS" ;;
    --scope-metrics-scopes) key="SCOPE_METRICS_SCOPES" ;;
    --scope-max-projects) key="SCOPE_MAX_PROJECTS" ;;
    --scope-exclude-projects) key="SCOPE_EXCLUDE_PROJECTS" ;;
    --litellm-redaction-ip-action) key="LITELLM_REDACTION_IP_ACTION" ;;
    --litellm-redaction-ip-allow-cidrs) key="LITELLM_REDACTION_IP_ALLOW_CIDRS" ;;
    --scoped-sa-pool-max-accounts) key="SCOPED_SA_POOL_MAX_ACCOUNTS" ;;
    *) key="SCOPE_EXCLUDE_CLUSTERS" ;;
  esac
  print_error "${flag}= was given an empty value."
  print_info "To clear it, set ${key}= (empty) in install.env and re-run; to keep the recorded value, omit the flag."
  exit 1
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -y|--yes|--non-interactive) PARAM_NON_INTERACTIVE="true"; shift ;;
      --generate-only) PARAM_GENERATE_ONLY="true"; shift ;;
      --dry-run) PARAM_DRY_RUN="true"; shift ;;
      --menu|--config|--configure|menu|config) PARAM_MENU_MODE="true"; shift ;;
      --gcp-project-id=*) PARAM_PROJECT_ID="${1#*=}"; shift ;;
      --gcp-region=*) PARAM_REGION="${1#*=}"; shift ;;
      --gke-cluster-name=*) PARAM_CLUSTER_NAME="${1#*=}"; shift ;;
      --gke-cluster-mode=*) PARAM_CLUSTER_MODE="${1#*=}"; shift ;;
      --agent-namespace=*) PARAM_AGENT_NAMESPACE="${1#*=}"; shift ;;
      --sizing-profile=*)
        PARAM_PLATFORM_AGENT_SIZING_PROFILE="${1#*=}"
        PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED="true"
        require_defaulted_flag_value "${1%%=*}" "$PARAM_PLATFORM_AGENT_SIZING_PROFILE"
        shift ;;
      --model-provider=*) PARAM_MODEL_PROVIDER="${1#*=}"; shift ;;
      --model-default-name=*) PARAM_MODEL_DEFAULT_NAME="${1#*=}"; PARAM_MODEL_DEFAULT_NAME_PASSED="true"; shift ;;
      --model-max-tokens=*) PARAM_MODEL_MAX_TOKENS="${1#*=}"; shift ;;
      --litellm-redaction|--litellm-redaction=*)
        PARAM_LITELLM_REDACTION_ENABLED="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_LITELLM_REDACTION_ENABLED"; shift ;;
      --litellm-redaction-ip-action=*)
        PARAM_LITELLM_REDACTION_IP_ACTION="${1#*=}"; PARAM_LITELLM_REDACTION_IP_ACTION_PASSED="true"
        require_scope_flag_value "${1%%=*}" "$PARAM_LITELLM_REDACTION_IP_ACTION"; shift ;;
      --litellm-redaction-ip-allow-cidrs=*)
        PARAM_LITELLM_REDACTION_IP_ALLOW_CIDRS="${1#*=}"
        require_scope_flag_value "${1%%=*}" "$PARAM_LITELLM_REDACTION_IP_ALLOW_CIDRS"; shift ;;
      --vertex-project-id=*) PARAM_VERTEX_PROJECT_ID="${1#*=}"; shift ;;
      --vertex-location=*) PARAM_VERTEX_LOCATION="${1#*=}"; shift ;;
      --vertex-manage-serving-project=*) PARAM_VERTEX_MANAGE_SERVING_PROJECT="${1#*=}"; shift ;;
      --gemini-api-key=*) PARAM_GEMINI_API_KEY="${1#*=}"; shift ;;
      --openai-api-key=*) PARAM_OPENAI_API_KEY="${1#*=}"; shift ;;
      --anthropic-api-key=*) PARAM_ANTHROPIC_API_KEY="${1#*=}"; shift ;;
      --openai-compatible-api-base=*) PARAM_OPENAI_COMPATIBLE_API_BASE="${1#*=}"; shift ;;
      --openai-compatible-target-port=*) PARAM_OPENAI_COMPATIBLE_TARGET_PORT="${1#*=}"; shift ;;
      --openai-compatible-egress-cidrs=*) PARAM_OPENAI_COMPATIBLE_EGRESS_CIDRS="${1#*=}"; shift ;;
      --openai-compatible-ca-secret-name=*) PARAM_OPENAI_COMPATIBLE_CA_SECRET_NAME="${1#*=}"; shift ;;
      --openai-compatible-api-key=*) PARAM_OPENAI_COMPATIBLE_API_KEY="${1#*=}"; shift ;;
      --litellm-env-secret=*) PARAM_LITELLM_ENV_SECRET_NAME="${1#*=}"; shift ;;
      --gitops-org=*) PARAM_GITOPS_ORG="${1#*=}"; shift ;;
      --gitops-repo=*) PARAM_GITOPS_REPO="${1#*=}"; PARAM_GITOPS_REPO_FROM_FLAG="true"; shift ;;
      --gitops-forge=*) PARAM_GITOPS_FORGE="${1#*=}"; shift ;;
      --gitops-host=*) PARAM_GITOPS_HOST="${1#*=}"; PARAM_GITOPS_HOST_FROM_FLAG="true"; shift ;;
      --gitlab-token-file=*|--gitops-token-file=*) PARAM_GITLAB_TOKEN_FILE="${1#*=}"; shift ;;
      --gitlab-token-secret=*|--gitops-token-secret=*) PARAM_GITLAB_TOKEN_SECRET="${1#*=}"; PARAM_GITLAB_TOKEN_SECRET_FROM_FLAG="true"; shift ;;
      --gitops-identity=*) PARAM_GITOPS_IDENTITY="${1#*=}"; PARAM_GITOPS_IDENTITY_FROM_FLAG="true"; shift ;;
      --gitops-ca-file=*) PARAM_GITOPS_CA_FILE="${1#*=}"; PARAM_GITOPS_CA_FILE_FROM_FLAG="true"; shift ;;
      --github-app-id=*) PARAM_GITHUB_APP_ID="${1#*=}"; PARAM_GITHUB_APP_FROM_FLAG="true"; PARAM_GITHUB_APP_ID_FROM_FLAG="true"; shift ;;
      --github-pem-path=*) PARAM_GITHUB_PEM_PATH="${1#*=}"; PARAM_GITHUB_APP_FROM_FLAG="true"; PARAM_GITHUB_PEM_PATH_FROM_FLAG="true"; shift ;;
      --kms-keyring=*) PARAM_KMS_KEYRING="${1#*=}"; PARAM_KMS_KEYRING_GIVEN="true"; shift ;;
      --kms-key=*) PARAM_KMS_KEY="${1#*=}"; PARAM_KMS_KEY_GIVEN="true"; shift ;;
      --permission-set=*) PARAM_PERMISSION_SET="${1#*=}"; shift ;;
      --custom-roles=*) PARAM_CUSTOM_ROLES="${1#*=}"; shift ;;
      --scope-projects=*)
        PARAM_SCOPE_PROJECTS="${1#*=}"; SCOPE_FLAG_PASSED="true"
        require_scope_flag_value "${1%%=*}" "$PARAM_SCOPE_PROJECTS"; shift ;;
      --scope-folders=*)
        PARAM_SCOPE_FOLDERS="${1#*=}"; SCOPE_FLAG_PASSED="true"
        require_scope_flag_value "${1%%=*}" "$PARAM_SCOPE_FOLDERS"; shift ;;
      --scope-organizations=*)
        PARAM_SCOPE_ORGANIZATIONS="${1#*=}"; SCOPE_FLAG_PASSED="true"
        require_scope_flag_value "${1%%=*}" "$PARAM_SCOPE_ORGANIZATIONS"; shift ;;
      --scope-shared-vpc-hosts=*)
        PARAM_SCOPE_SHARED_VPC_HOSTS="${1#*=}"; SCOPE_FLAG_PASSED="true"
        require_scope_flag_value "${1%%=*}" "$PARAM_SCOPE_SHARED_VPC_HOSTS"; shift ;;
      --scope-metrics-scopes=*)
        PARAM_SCOPE_METRICS_SCOPES="${1#*=}"; SCOPE_FLAG_PASSED="true"
        require_scope_flag_value "${1%%=*}" "$PARAM_SCOPE_METRICS_SCOPES"; shift ;;
      --scope-max-projects=*)
        PARAM_SCOPE_MAX_PROJECTS="${1#*=}"; SCOPE_FLAG_PASSED="true"
        require_scope_flag_value "${1%%=*}" "$PARAM_SCOPE_MAX_PROJECTS"; shift ;;
      --scope-exclude-projects=*)
        PARAM_SCOPE_EXCLUDE_PROJECTS="${1#*=}"; SCOPE_FLAG_PASSED="true"
        require_scope_flag_value "${1%%=*}" "$PARAM_SCOPE_EXCLUDE_PROJECTS"; shift ;;
      --scope-exclude-clusters=*)
        PARAM_SCOPE_EXCLUDE_CLUSTERS="${1#*=}"; SCOPE_FLAG_PASSED="true"
        require_scope_flag_value "${1%%=*}" "$PARAM_SCOPE_EXCLUDE_CLUSTERS"; shift ;;
      --scoped-sa-pool-enabled|--scoped-sa-pool-enabled=*)
        SCOPE_FLAG_PASSED="true"
        PARAM_SCOPED_SA_POOL_ENABLED="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_SCOPED_SA_POOL_ENABLED"; shift ;;
      # An empty cap cannot mean "the recorded one" (the flag overrides the
      # file) and must not mean "no cap" in silence; refused like a scope flag.
      --scoped-sa-pool-max-accounts=*)
        SCOPE_FLAG_PASSED="true"
        PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS="${1#*=}"
        require_scope_flag_value "${1%%=*}" "$PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS"; shift ;;
      --enable-gvisor|--enable-gvisor=*) PARAM_ENABLE_GVISOR="$(flag_bool_value "$1")"; PARAM_ENABLE_GVISOR_EXPLICIT="true"; shift ;;
      # Validated here and again in main(). The second check is not redundant:
      # PARAM_ENABLE_WEBUI is seeded from the recorded value and resolved with
      # ${VAR:-...}, which reads an empty assignment as "unset" and hands back
      # DEFAULT_ENABLE_WEBUI -- so `--enable-hermes-dashboard=` out of a wrapper
      # expanding an unset variable arrived at main() as a valid "false" and
      # took a running dashboard down. Only parse_args still knows the value
      # came from the command line.
      --enable-hermes-dashboard|--enable-hermes-dashboard=*)
        PARAM_ENABLE_WEBUI="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_ENABLE_WEBUI"; shift ;;
      --enable-web-console|--enable-web-console=*)
        PARAM_ENABLE_WEB_CONSOLE="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_ENABLE_WEB_CONSOLE"; shift ;;
      --user-profile-enabled=*) PARAM_USER_PROFILE_ENABLED="${1#*=}"; shift ;;
      --enable-gke-backup-plan|--enable-gke-backup-plan=*)
        PARAM_ENABLE_GKE_BACKUP_PLAN="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_ENABLE_GKE_BACKUP_PLAN"; shift ;;
      --disallow-secrets-read|--disallow-secrets-read=*)
        PARAM_DISALLOW_SECRETS_READ="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_DISALLOW_SECRETS_READ"; shift ;;
      --enable-pubsub-platform|--enable-pubsub|--enable-pubsub-platform=*|--enable-pubsub=*)
        PARAM_ENABLE_PUBSUB_PLATFORM="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_ENABLE_PUBSUB_PLATFORM"; shift ;;
      --enable-stockout-investigator|--enable-stockout|--enable-stockout-investigator=*|--enable-stockout=*)
        PARAM_ENABLE_STOCKOUT_INVESTIGATOR="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
        PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED="true"
        PARAM_ENABLE_STOCKOUT_INVESTIGATOR_SET="true"
        shift ;;
      --enable-drift-detector|--enable-drift|--enable-drift-detector=*|--enable-drift=*)
        PARAM_ENABLE_DRIFT_DETECTOR="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_ENABLE_DRIFT_DETECTOR"; shift ;;
      # Validated for emptiness here, ahead of resolve_shared_defaults.
      # PARAM_MEMORY is seeded from MEMORY and resolved with
      # ${PARAM_MEMORY:-$DEFAULT_MEMORY}, so `--memory=` out of a wrapper
      # expanding an unset variable would arrive at main() as the well-formed
      # default ("file") WITH PARAM_MEMORY_EXPLICIT="true" -- replacing a
      # recorded MEMORY=hindsight and telling write_tfvars_from_state not to
      # probe the live cluster before planning hindsight-postgresql away.
      --memory=*)
        PARAM_MEMORY="${1#*=}"
        if [ -n "$PARAM_MEMORY" ]; then
          PARAM_MEMORY_EXPLICIT="true"
        else
          print_error "--memory= was given an empty value."
          print_info "Pass --memory=off, --memory=file, or --memory=hindsight, or omit the flag to keep the recorded setting."
          exit 1
        fi
        shift
        ;;
      --image-tag=*) PARAM_IMAGE_TAG="${1#*=}"; shift ;;
      --registry-prefix=*) PARAM_REGISTRY_PREFIX="${1#*=}"; shift ;;
      --third-party-registry-prefix=*) PARAM_THIRD_PARTY_REGISTRY_PREFIX="${1#*=}"; shift ;;
      --allow-unverified-source|--allow-dirty) PARAM_ALLOW_UNVERIFIED_SOURCE="true"; shift ;;
      --enable-google-chat|--google-chat|--enable-google-chat=*|--google-chat=*)
        PARAM_ENABLE_GOOGLE_CHAT="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_ENABLE_GOOGLE_CHAT"
        note_install_env_flag GOOGLE_CHAT_ENABLED "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_BOOL" PARAM_ENABLE_GOOGLE_CHAT DEFAULT_GOOGLE_CHAT_ENABLED
        shift ;;
      --enable-slack|--enable-slack=*)
        PARAM_ENABLE_SLACK="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_ENABLE_SLACK"
        note_install_env_flag SLACK_ENABLED "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_BOOL" PARAM_ENABLE_SLACK DEFAULT_SLACK_ENABLED
        shift ;;
      --google-chat-allowed-users=*)
        PARAM_ALLOWED_USERS="${1#*=}"
        note_install_env_flag ALLOWED_USERS "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_LIST" PARAM_ALLOWED_USERS
        shift ;;
      --slack-bot-token=*)
        PARAM_SLACK_BOT_TOKEN="${1#*=}"
        note_install_env_flag SLACK_BOT_TOKEN "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_CREDENTIAL" PARAM_SLACK_BOT_TOKEN
        shift ;;
      --slack-app-token=*)
        PARAM_SLACK_APP_TOKEN="${1#*=}"
        note_install_env_flag SLACK_APP_TOKEN "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_CREDENTIAL" PARAM_SLACK_APP_TOKEN
        shift ;;
      --slack-allowed-users=*)
        PARAM_SLACK_ALLOWED_USERS="${1#*=}"
        note_install_env_flag SLACK_ALLOWED_USERS "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_LIST" PARAM_SLACK_ALLOWED_USERS
        shift ;;
      --slack-home-channel=*)
        PARAM_SLACK_HOME_CHANNEL="${1#*=}"
        note_install_env_flag SLACK_HOME_CHANNEL "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_STRING" PARAM_SLACK_HOME_CHANNEL
        shift ;;
      --slack-home-channel-name=*)
        PARAM_SLACK_HOME_CHANNEL_NAME="${1#*=}"
        note_install_env_flag SLACK_HOME_CHANNEL_NAME "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_STRING" PARAM_SLACK_HOME_CHANNEL_NAME
        shift ;;
      --slack-home-channel-policy=*)
        PARAM_SLACK_HOME_CHANNEL_POLICY="${1#*=}"
        note_install_env_flag SLACK_HOME_CHANNEL_POLICY "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_STRING" PARAM_SLACK_HOME_CHANNEL_POLICY
        shift ;;
      --chat-project-id=*)
        PARAM_CHAT_PROJECT_ID="${1#*=}"
        note_install_env_flag CHAT_PROJECT_ID "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_STRING" PARAM_CHAT_PROJECT_ID
        shift ;;
      --chat-manage-project|--chat-manage-project=*)
        PARAM_CHAT_MANAGE_PROJECT="$(flag_bool_value "$1")"
        validate_bool_flag_value "${1%%=*}" "$PARAM_CHAT_MANAGE_PROJECT"
        note_install_env_flag CHAT_MANAGE_PROJECT "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_BOOL" PARAM_CHAT_MANAGE_PROJECT DEFAULT_CHAT_MANAGE_PROJECT
        shift ;;
      --chat-topic-name=*)
        PARAM_CHAT_TOPIC_NAME="${1#*=}"
        require_defaulted_flag_value "${1%%=*}" "$PARAM_CHAT_TOPIC_NAME"
        note_install_env_flag CHAT_TOPIC_NAME "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_STRING" PARAM_CHAT_TOPIC_NAME DEFAULT_CHAT_TOPIC_NAME
        shift ;;
      --chat-sub-name=*) PARAM_CHAT_SUB_NAME="${1#*=}"; CLI_CHAT_SUB_NAME="${1#*=}"; shift ;;
      --google-chat-mode=*)
        PARAM_GOOGLE_CHAT_MODE="${1#*=}"
        require_defaulted_flag_value "${1%%=*}" "$PARAM_GOOGLE_CHAT_MODE"
        # Here and not only at step 6, so the step-2 install.env check never
        # tells the operator to record a mode step 6 and variables.tf refuse.
        if [[ ! "$PARAM_GOOGLE_CHAT_MODE" =~ ^(default|debug)$ ]]; then
          print_error "--google-chat-mode must be either 'default' or 'debug'."
          exit 1
        fi
        note_install_env_flag GOOGLE_CHAT_MODE "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_STRING" PARAM_GOOGLE_CHAT_MODE DEFAULT_GOOGLE_CHAT_MODE
        shift ;;
      --google-chat-home-channel=*)
        PARAM_GOOGLE_CHAT_HOME_CHANNEL="${1#*=}"
        note_install_env_flag GOOGLE_CHAT_HOME_CHANNEL "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_STRING" PARAM_GOOGLE_CHAT_HOME_CHANNEL
        shift ;;
      --google-chat-home-channel-policy=*)
        PARAM_GOOGLE_CHAT_HOME_CHANNEL_POLICY="${1#*=}"
        note_install_env_flag GOOGLE_CHAT_HOME_CHANNEL_POLICY "${1%%=*}" "$INSTALL_ENV_FLAG_KIND_STRING" PARAM_GOOGLE_CHAT_HOME_CHANNEL_POLICY
        shift ;;
      --migrate-node-pools=*)
        PARAM_MIGRATE_NODE_POOLS="${1#*=}"
        PARAM_MIGRATE_NODE_POOLS_PASSED="true"
        shift
        ;;
      --migrate-node-pools)
        PARAM_MIGRATE_NODE_POOLS="true"
        PARAM_MIGRATE_NODE_POOLS_PASSED="true"
        shift
        ;;
      --enable-network-policy=*)
        PARAM_ENABLE_NETWORK_POLICY="${1#*=}"
        PARAM_ENABLE_NETWORK_POLICY_PASSED="true"
        shift
        ;;
      --enable-network-policy)
        PARAM_ENABLE_NETWORK_POLICY="true"
        PARAM_ENABLE_NETWORK_POLICY_PASSED="true"
        shift
        ;;
      --accept-no-network-policy=*)
        PARAM_ACCEPT_NO_NETWORK_POLICY="${1#*=}"
        PARAM_ACCEPT_NO_NETWORK_POLICY_PASSED="true"
        shift
        ;;
      --accept-no-network-policy)
        PARAM_ACCEPT_NO_NETWORK_POLICY="true"
        PARAM_ACCEPT_NO_NETWORK_POLICY_PASSED="true"
        shift
        ;;
      -h|--help|-\?|help) show_help; exit 0 ;;
      *) print_error "Unknown parameter: $1"; show_help >&2; return 2 ;;
    esac
  done
}

get_term_width() {
  local cols
  cols=$(tput cols 2>/dev/null || echo 80)
  if ! [[ "$cols" =~ ^[0-9]+$ ]] || [ "$cols" -lt 40 ]; then
    cols=80
  fi
  echo "$cols"
}

draw_separator() {
  local width
  width=$(get_term_width)
  if [ "$width" -gt 75 ]; then
    width=75
  fi
  printf '%*s' "$width" '' | tr ' ' '='
  printf '\n'
}

print_banner() {
  local term_w
  term_w=$(get_term_width)

  printf '%b\n' "${C_CYAN}${C_BOLD}"
  draw_separator

  if [ "$term_w" -ge 60 ]; then
    cat << "EOF"
    __ ____  ______  ______     ___   _____________   _____________
   / //_/ / / / __ )/ ____/    /   | / ____/ ____/ | / /_  __/ ___/
  / ,< / / / / __  / __/______/ /| |/ / __/ __/ /  |/ / / /  \__ \
 / /| / /_/ / /_/ / /__/_____/ ___ / /_/ / /___/ /|  / / /  ___/ /
/_/ |_\____/_____/_____/    /_/  |_\____/_____/_/ |_/ /_/  /____/
EOF
  else
    printf '%b\n' "🤖 KUBE-AGENTS PLATFORM HARNESS"
  fi

  printf '\n%b\n' "🤖 Kubernetes Agentic Harness (kube-agents) Zero-Friction Installer"
  draw_separator
  printf '%b\n\n' "${C_RESET}"
}

# Minimum tool versions, kept in scripts/installer/min_versions.sh so the
# numbers live in exactly one place. This installer is also downloaded and run
# on its own, before any checkout exists, so the source is guarded: in that
# case source_provisioning_helpers re-sources this file out of the clone at
# step 2, main enforces the gcloud and terraform floors immediately after, and
# import_github_pem enforces the Go floor at step 12.
_script_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || echo "")"
_min_versions="${_script_dir}/scripts/installer/min_versions.sh"
MIN_VERSIONS_LOADED="false"
if [ -r "$_min_versions" ]; then
  # CI runs shellcheck without -x, so the source= hint alone still raises
  # SC1091 for a file it was not handed as input.
  # shellcheck source=scripts/installer/min_versions.sh disable=SC1091
  source "$_min_versions"
  MIN_VERSIONS_LOADED="true"
else
  # Reached when install.sh runs without the repository beside it, which is
  # the documented `curl … | bash` path. Every require_min_* the script calls
  # needs an arm here: the calls are unguarded, so a missing one is not a
  # skipped check but an undefined command, and `set -u`/`|| return 1` turns
  # that 127 into a failure of whatever was being attempted.
  #
  # These stubs hold only until the clone arrives at step 2. Once
  # source_provisioning_helpers sources the clone's min_versions.sh, main
  # enforces the gcloud and terraform floors immediately afterwards (because
  # MIN_VERSIONS_LOADED is still false), and step 12 enforces the Go floor on
  # the real check as well.
  require_min_gcloud_version() { return 0; }
  require_min_terraform_version() { return 0; }
  require_min_go_version() { return 0; }
fi
unset _min_versions

validate_immutable_ref() {
  local ref="${1:-}"
  if [ -z "$ref" ]; then
    print_error "An immutable image/source ref is required. Pass --image-tag with a validated release tag or full commit SHA."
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

# Resolves the shape a run that CREATES a cluster will build, given what the
# caller asked for ($1, may be empty) and the location ($2). Echoes the mode
# and nothing else, so the caller can compare and explain.
#
# A function rather than an inline `:-` because this one line is what a bare
# ./install.sh actually builds, and the inline form was untestable: install.sh
# exports CLUSTER_MODE before the generator ever reads it, so
# installer_common.sh's own fallback never decides anything for this front
# door, and a test of that fallback proves nothing about this.
resolve_creatable_cluster_mode() {
  local requested="${1:-}" location="${2:-}"
  if [ -n "$requested" ]; then
    echo "$requested"
    return 0
  fi
  # A defaulted Autopilot steps aside at a zonal location rather than failing:
  # nobody asked for Autopilot here, and the alternative is an abort blaming
  # --gcp-region for a shape the installer chose itself. An explicit
  # --gke-cluster-mode=autopilot still fails in require_creatable_cluster_mode —
  # that request is impossible, not merely inconvenient.
  if [ "${DEFAULT_CLUSTER_MODE}" = "autopilot" ] && ! location_is_region "$location"; then
    echo "standard"
    return 0
  fi
  echo "${DEFAULT_CLUSTER_MODE}"
}

# A cluster shape this install can create in this location. is_valid_cluster_mode
# comes from installer_common.sh, so this runs after the workspace step.
#
# The region rule is the gke-cluster module's Autopilot precondition, checked
# here as well because reaching it costs the whole interview first: a location
# that only turns out to be wrong at terraform validate has already collected
# every API key and integration answer.
require_creatable_cluster_mode() {
  local mode="${1:-}" location="${2:-}"
  if ! is_valid_cluster_mode "$mode"; then
    print_error "--gke-cluster-mode must be either autopilot or standard (got '${mode}')."
    exit 1
  fi
  if [ "$mode" = "autopilot" ] && ! location_is_region "$location"; then
    print_error "GKE Autopilot clusters are regional: --gcp-region must be a region such as us-central1, not '${location}'."
    print_info "For a zonal cluster, pass --gke-cluster-mode=standard."
    exit 1
  fi
}

# How to open the web console. Unless the install's Helm values set
# webConsole.gateway, it is reached only by port-forward: its Service is
# ClusterIP behind a deny-all NetworkPolicy, and it answers only on localhost.
# The console pod is not sandboxed, so port-forward reaches it even when the
# agent runs under gVisor. The installer does not read webConsole.gateway, so
# the last line is worded to hold whether or not it is set.
print_web_console_access() {
  local namespace=$1
  echo -e "  • ${C_CYAN}Web Console:${C_RESET} ${C_GREEN}Enabled${C_RESET}"
  echo -e "    ${C_YELLOW}Workstation Access Command:${C_RESET} kubectl port-forward svc/${WEB_CONSOLE_SERVICE} -n ${namespace} ${WEB_CONSOLE_PORT}:${WEB_CONSOLE_PORT}"
  echo -e "    ${C_YELLOW}Browser URL:${C_RESET} ${C_UNDERLINE}http://localhost:${WEB_CONSOLE_PORT}${C_RESET}"
  echo -e "    If the Helm values set webConsole.gateway, it also answers through your ingress gateway on the hosts in webConsole.gateway.hosts: ${C_UNDERLINE}${WEB_CONSOLE_GATEWAY_DOCS_URL}${C_RESET}"
}

# The five fields of EVENT_WATCHER_STATE_JSONPATH on the live PlatformAgent,
# as "name|watcher|drift|exclude entry|exclude list". A field that the
# PlatformAgent does not set is empty: the watcher then runs, the drift
# detector is not set to run, and no event is excluded.
# EVENT_WATCHER_STATE_UNREAD when the read failed. $1 namespace, $2 context.
live_event_watcher_state() {
  local value
  if value="$( (trap - ERR; kubectl --context "$2" --request-timeout="$KUBECTL_PROBE_REQUEST_TIMEOUT" \
    get "$PLATFORM_AGENT_CRD_NAME" -n "$1" -o "jsonpath=${EVENT_WATCHER_STATE_JSONPATH}" 2>/dev/null) )"; then
    printf '%s' "$value"
  else
    printf '%s' "$EVENT_WATCHER_STATE_UNREAD"
  fi
}

# One ceiling for the closing summary: the install.env key $1 of this run, or
# the image default $2 when the key is empty. 0 removes the cap.
alert_daily_limit_summary() {
  local key=$1 value
  value="${!key:-}"
  if [ -z "$value" ]; then
    printf '%s (default)' "$2"
  elif [ "$((10#$value))" -eq 0 ]; then
    printf 'no cap'
  else
    printf '%s' "$((10#$value))"
  fi
}

# The closing summary's lines on alerts: whether the event watcher runs, and
# the daily alert ceilings as install.env sets them, with the keys that change
# them. $1 is live_event_watcher_state's answer; an empty answer counts as a
# failed read. Only a watcher field of "false" stops the watcher. The
# GitOpsDrift ceiling and its key follow the drift field: "true" sets the
# detector to run, and the summary says that it is set to run, not that the
# operator started it. With another value, no alert counts against that
# ceiling. A failed read keeps the three ceilings and has no line on the
# detector, because it says nothing about it. The ceilings are not read from
# the PlatformAgent, so an entry that reached its spec.deployment.env another
# way is not in this text.
print_event_watcher_summary() {
  local agent="" watcher="${1:-$EVENT_WATCHER_STATE_UNREAD}" drift="" exclude_entry="" exclude="" drift_ceiling=""
  local ceiling_keys="${C_BOLD}ALERT_DAILY_LIMIT_CRITICAL${C_RESET} or ${C_BOLD}ALERT_DAILY_LIMIT_WARNING${C_RESET}"
  if [ "$watcher" != "$EVENT_WATCHER_STATE_UNREAD" ]; then
    IFS='|' read -r agent watcher drift exclude_entry exclude <<<"$watcher"
  fi
  case "$watcher" in
    false)
      echo -e "  • ${C_CYAN}Event Watcher:${C_RESET} Off (spec.harness.eventWatcher.enabled is false on the PlatformAgent ${agent}, so no cluster event raises an alert)" ;;
    "$EVENT_WATCHER_STATE_UNREAD")
      echo -e "  • ${C_CYAN}Event Watcher:${C_RESET} On by default (this run could not read its state from the PlatformAgent)" ;;
    *)
      if [ -n "$exclude" ] && [ "$exclude" != "$EVENT_WATCHER_NO_EXCLUDE_RULES" ]; then
        echo -e "  • ${C_CYAN}Event Watcher:${C_RESET} ${C_GREEN}On${C_RESET} (PlatformAgent ${agent}: Warning and Critical events raise alerts, except the events that a spec.harness.eventWatcher.alertExclude rule matches)"
      elif [ -n "$exclude_entry" ]; then
        echo -e "  • ${C_CYAN}Event Watcher:${C_RESET} ${C_GREEN}On${C_RESET} (PlatformAgent ${agent}: Warning and Critical events raise alerts, except the events that the ${exclude_entry} entry of spec.deployment.env excludes)"
      else
        echo -e "  • ${C_CYAN}Event Watcher:${C_RESET} ${C_GREEN}On${C_RESET} (PlatformAgent ${agent}: Warning and Critical events in every watched cluster raise alerts)"
      fi ;;
  esac
  if [ "$watcher" = "$EVENT_WATCHER_STATE_UNREAD" ] || [ "$drift" = "true" ]; then
    drift_ceiling=", GitOpsDrift $(alert_daily_limit_summary ALERT_DAILY_LIMIT_DRIFT "$ALERT_DAILY_LIMIT_DEFAULT_DRIFT")"
    ceiling_keys="${C_BOLD}ALERT_DAILY_LIMIT_CRITICAL${C_RESET}, ${C_BOLD}ALERT_DAILY_LIMIT_WARNING${C_RESET} or ${C_BOLD}ALERT_DAILY_LIMIT_DRIFT${C_RESET}"
  fi
  echo -e "  • ${C_CYAN}Daily Alert Ceiling (install.env):${C_RESET} Critical $(alert_daily_limit_summary ALERT_DAILY_LIMIT_CRITICAL "$ALERT_DAILY_LIMIT_DEFAULT_CRITICAL"), Warning $(alert_daily_limit_summary ALERT_DAILY_LIMIT_WARNING "$ALERT_DAILY_LIMIT_DEFAULT_WARNING")${drift_ceiling} alerts a day, counted across all clusters"
  if [ -z "$drift_ceiling" ]; then
    echo -e "    The drift detector is not set to run on the PlatformAgent ${agent} (${C_BOLD}ENABLE_DRIFT_DETECTOR${C_RESET} in install.env), so no alert counts against a GitOpsDrift ceiling."
  elif [ "$watcher" != "$EVENT_WATCHER_STATE_UNREAD" ]; then
    echo -e "    The drift detector is set to run on the PlatformAgent ${agent}."
  fi
  echo -e "    An alert past its ceiling does not go to chat, and no triage starts. The count resets at 00:00 UTC."
  echo -e "    Change a ceiling with ${ceiling_keys} in install.env: ${C_UNDERLINE}${ALERT_DAILY_LIMIT_DOCS_URL}${C_RESET}"
}

# How GKE writes the shape. bash 3.2, still macOS's /bin/bash, has no ${var^}.
cluster_mode_label() {
  case "${1:-}" in
    autopilot) echo "Autopilot" ;;
    *) echo "Standard" ;;
  esac
}

# A release-line checkout between stamps. A patch is stamped as a child of the
# line's head, so every backport that lands on release/<X.Y> after a release
# descends from a stamped commit and carries its BAKED_RELEASE_VERSION, which is
# the previous release's. True when this is a Git checkout whose HEAD descends
# from the baked release's commit without being it: unreleased development on
# the line, whose images are built per commit, so the release's tag is not the
# tag to default to. Exactly the tag's commit is the release checkout, and a
# HEAD that is neither is left to verify_local_source_ref, which refuses the
# mismatch as before. A tag the checkout does not hold reads as "not past": the
# release's own commit is on the line's history, so a clone of the line brings
# the tag with it, and a checkout that lacks it is not one of these (the
# refusal that follows says to fetch the tags). And only when the script that
# is running is that checkout's own install.sh, carrying the same version: the
# baked version belongs to the running script, so a release's piped installer
# keeps its release as the default wherever it runs, whether standing in some
# other checkout or resolving its sources to a HOME clone that has moved onto
# a line, and verify_local_source_ref then fetches or refuses as before.
# The directory this script runs from, when that is a kube-agents checkout;
# empty under `curl … | bash`, where no file names one (BASH_SOURCE is then
# empty, `main`, or the interpreter's path, none of which is a file in a
# checkout). What acquire_source_repo prefers as the sources, so the
# release-line reads below judge the same tree it will install from, whatever
# the working directory is.
script_checkout_dir() {
  local script_path="${BASH_SOURCE[0]:-}" script_dir=""
  if [ -n "$script_path" ] && [ -f "$script_path" ]; then
    script_dir="$(cd "$(dirname "$script_path")" 2>/dev/null && pwd -P)"
  fi
  if [ -n "$script_dir" ] && [ -f "${script_dir}/${KUBE_AGENTS_INSTALLER_COMMON_MARKER}" ]; then
    printf '%s' "$script_dir"
  fi
}

# What release a source tree says it is, or "" when it says nothing.
#
# Two statements are consulted, because the bundle marker is not the only shape
# a stale tree arrives in. A bundle this repository packaged carries the marker.
# A copy of one with the marker removed, a tree from a release predating the
# marker, or a release-line Git checkout still carries the version
# package_release_bundle.sh stamps into every root script, so the tree's own
# root scripts answer where the marker cannot.
#
# The order among those scripts matters, and install.sh is deliberately last.
# The way an operator runs a newer installer against an older unpacked tree is
# `curl -o install.sh …/<new>/install.sh` inside it — which overwrites the one
# file being consulted, so it would report the new version and the tree would
# pass as matching while carrying the old release's Terraform, charts and CRDs.
# The packager stamps upgrade.sh and uninstall.sh with the same version, and
# neither is in the way of that download, so they answer for the tree rather
# than for the script that happens to be running.
#
# What this still cannot see: a tree that was never stamped at all -- GitHub's
# auto-generated "Source code" archive of a tag is the plain repository content,
# where BAKED_RELEASE_VERSION is empty. Such a directory is indistinguishable
# from any other unversioned directory, and verify_local_source_ref accepts it
# on the running script's baked version, which is what
# tests/test_install_script.py's
# test_verify_local_source_ref_accepts_baked_release_in_non_git_dir pins.
release_version_of_source_tree() {
  local repo_dir="${1:-.}"
  local marker="${repo_dir}/${KUBE_AGENTS_RELEASE_BUNDLE_MARKER}"
  local declared=""

  if [ -f "$marker" ]; then
    declared="$(grep -E "$RELEASE_BUNDLE_VERSION_KEY_RE" "$marker" 2>/dev/null | cut -d'=' -f2- | tr -d '[:space:]' || echo "")"
    if [ -z "$declared" ]; then
      declared="$(grep -E "$RELEASE_BUNDLE_TAG_KEY_RE" "$marker" 2>/dev/null | cut -d'=' -f2- | tr -d '[:space:]' || echo "")"
    fi
  fi
  if [ -z "$declared" ]; then
    local stamped_script
    for stamped_script in "${KUBE_AGENTS_STAMPED_SCRIPTS[@]}"; do
      [ -f "${repo_dir}/${stamped_script}" ] || continue
      declared="$(grep -m1 -E "$BAKED_RELEASE_VERSION_LINE_RE" "${repo_dir}/${stamped_script}" 2>/dev/null | cut -d'=' -f2- | tr -d '"'"'"'[:space:]' || echo "")"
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

# What stands between such a tree and being recognised, for the refusals that
# follow, mirroring checkout_is_past_baked_release's conditions: the release's
# tag not fetched, or a shallow history the ancestry walk cannot cross (a
# `--depth 1` clone of the line, which `git fetch --tags` alone does not mend);
# else a running install.sh that is not the tree's own (piped, or run from
# elsewhere); else a HEAD that does not descend from the release, which no
# fetch mends. Printed only for a tree whose own scripts carry the version;
# the caller checks that.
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
  local own_images="pass --image-tag ${head_commit:-<full commit SHA>} for this commit's own images"
  if [ "$script_dir" != "$(cd "$repo_dir" 2>/dev/null && pwd -P)" ]; then
    # A piped release install.sh, or one run from another directory: only the
    # checkout's own install.sh recognises a release-line checkout, so that comes
    # first, with whatever fetch it would also need.
    print_info "This checkout's scripts carry release ${BAKED_RELEASE_VERSION} but it is not that release's commit, and the install.sh running is not this checkout's. If it is a checkout of a release line, run its own ./install.sh, which recognises that${remedies:+ once you ${remedies}}, or ${own_images}."
  elif [ "$descends" = "true" ]; then
    # Recognisable, and asked for the release by name anyway (--image-tag, or
    # IMAGE_TAG in the shell or install.env, naming the baked version): the
    # checkout is the line past it, not the release.
    print_info "This checkout is release line ${line} at ${head_commit:0:7}, $(git -C "$repo_dir" rev-list --count "${tag_commit}..HEAD" 2>/dev/null || echo "?") commit(s) past release ${BAKED_RELEASE_VERSION}, not that release. Check out tag ${BAKED_RELEASE_VERSION} for the release; run this checkout's ./install.sh with no --image-tag and IMAGE_TAG unset (in the shell and in install.env) to default to this commit's own images, or ${own_images}."
  elif [ -n "$remedies" ]; then
    print_info "This checkout's scripts carry release ${BAKED_RELEASE_VERSION} but it is not that release's commit. If it is a checkout of a release line, ${remedies} so the release it descends from can be recognised, or ${own_images}."
  else
    # Tag present, history complete, the checkout's own script running: HEAD
    # simply does not descend from the release (a cherry-picked or rebased
    # stamp). No fetch changes that.
    print_info "This checkout's scripts carry release ${BAKED_RELEASE_VERSION} but ${head_commit:0:7} is neither that release's commit nor a descendant of it, so it is not a release-line checkout past it. Check out tag ${BAKED_RELEASE_VERSION} for the release, or ${own_images}."
  fi
}

checkout_is_past_baked_release() {
  local repo_dir="${1:-.}" tag_commit head_commit own_dir
  [ -n "${BAKED_RELEASE_VERSION:-}" ] || return 1
  own_dir="$(script_checkout_dir)"
  [ -n "$own_dir" ] && [ "$own_dir" = "$(cd "$repo_dir" 2>/dev/null && pwd -P)" ] || return 1
  [ "$(release_version_of_source_tree "$repo_dir")" = "$BAKED_RELEASE_VERSION" ] || return 1
  tag_commit="$(git -C "$repo_dir" rev-parse --verify --quiet "refs/tags/${BAKED_RELEASE_VERSION}^{commit}" 2>/dev/null)" || return 1
  head_commit="$(git -C "$repo_dir" rev-parse --verify --quiet HEAD 2>/dev/null)" || return 1
  [ "$tag_commit" != "$head_commit" ] || return 1
  git -C "$repo_dir" merge-base --is-ancestor "$tag_commit" "$head_commit" 2>/dev/null
}

# The image tag doubles as the source ref that verify_local_source_ref checks the
# checkout against. When downloaded as an official release via curl | bash, the baked
# release tag takes precedence. In local Git checkouts, an exact SemVer release tag or
# HEAD commit SHA is used as the default.
default_image_tag() {
  local repo_dir="${1:-.}"
  # 1. Baked release version takes precedence (for curl | bash from official release URLs),
  #    except in a checkout of a release line that has moved past that release: there the
  #    baked version is the previous release's, and the checkout defaults the way a main
  #    checkout does, to its own HEAD, whose images a merge onto the line built. Returned
  #    here rather than through step 4, so a directory that happens to be named
  #    kube-agents-<X.Y.Z> (step 3) cannot hand the release back.
  #    Judged on the script's own checkout, which is what acquire_source_repo
  #    installs from, so running one checkout's install.sh from inside another
  #    resolves the same way as running it from its own directory.
  if [ -n "${BAKED_RELEASE_VERSION:-}" ]; then
    local own_dir
    own_dir="$(script_checkout_dir)"
    if [ -n "$own_dir" ] && checkout_is_past_baked_release "$own_dir"; then
      git -C "$own_dir" rev-parse HEAD 2>/dev/null || echo ""
      return 0
    fi
    echo "$BAKED_RELEASE_VERSION"
    return 0
  fi
  # Only a kube-agents checkout may supply the default. Without this guard,
  # running the curl | bash one-liner from inside any unrelated Git repository
  # would offer that repository's HEAD, which then fails at `git fetch` for a
  # ref the kube-agents clone has never heard of.
  if [ ! -f "${repo_dir}/scripts/installer/installer_common.sh" ]; then
    return 0
  fi
  # 2. Check if local git repo is checked out at an exact SemVer release tag
  local exact_tag=""
  exact_tag="$(git -C "$repo_dir" describe --tags --exact-match --match="[0-9]*" 2>/dev/null || echo "")"
  if [[ "$exact_tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$ ]]; then
    echo "$exact_tag"
    return 0
  fi
  # 3. Check if running inside an unpacked release archive directory (e.g. kube-agents-0.1.0 or kube-agents-0.2.0)
  local base_dir=""
  base_dir="$(basename "$(cd "$repo_dir" 2>/dev/null && pwd || echo "$repo_dir")")"
  if [[ "$base_dir" =~ ^kube-agents-([0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?)$ ]]; then
    echo "${BASH_REMATCH[1]}"
    return 0
  fi
  # 4. Fall back to local HEAD commit SHA for developer iterations
  git -C "$repo_dir" rev-parse HEAD 2>/dev/null || echo ""
}

# How that default is shown in a prompt: the full SHA is unreadable, so abbreviate
# it the way git does and say where it came from. Empty outside a Git worktree.
default_image_tag_label() {
  local repo_dir="${1:-.}"
  local tag
  tag="$(default_image_tag "$repo_dir")"
  if [ -z "$tag" ]; then
    return 0
  fi

  if [ -n "${BAKED_RELEASE_VERSION:-}" ] && [ "$tag" = "$BAKED_RELEASE_VERSION" ]; then
    printf 'official release %s' "$tag"
  elif [ -n "$(script_checkout_dir)" ] && checkout_is_past_baked_release "$(script_checkout_dir)"; then
    # Say what the checkout is, since its scripts still name the previous release.
    printf 'release line %s checkout %s, %s commit(s) past release %s' \
      "${BAKED_RELEASE_VERSION%.*}" "${tag:0:7}" \
      "$(git -C "$(script_checkout_dir)" rev-list --count "refs/tags/${BAKED_RELEASE_VERSION}..HEAD" 2>/dev/null || echo "?")" \
      "$BAKED_RELEASE_VERSION"
  elif [ "$tag" = "$(git -C "$repo_dir" describe --tags --exact-match --match="[0-9]*" 2>/dev/null || echo "")" ]; then
    printf 'release tag %s' "$tag"
  elif [[ "$(basename "$(cd "$repo_dir" 2>/dev/null && pwd || echo "$repo_dir")")" =~ ^kube-agents-${tag}$ ]]; then
    printf 'release archive %s' "$tag"
  else
    printf 'local HEAD checkout %s' "${tag:0:7}"
  fi
}

# Resolves the image tag to use: honors explicit requested tag first, falls back
# to the checkout/bundle default without prompting if found, or prompts interactively.
# Stores the resolved tag in the variable named by $1 rather than echoing it:
# callers run without a subshell, which prevents ERR trap firing on validation errors
# and keeps informational diagnostics on standard output.
resolve_effective_image_tag() {
  local dest_var="$1"
  local repo_dir="${2:-}"
  local requested_tag="${3:-}"
  printf -v "$dest_var" '%s' ""
  if [ -n "$requested_tag" ]; then
    if ! validate_immutable_ref "$requested_tag"; then
      return 1
    fi
    printf -v "$dest_var" '%s' "$requested_tag"
    return 0
  fi
  if [ -z "$repo_dir" ] || [ "$repo_dir" = "." ]; then
    if [ -f "${repo_dir:-.}/scripts/installer/installer_common.sh" ]; then
      repo_dir="${repo_dir:-.}"
    elif [ -n "${_state_repo_dir:-}" ]; then
      repo_dir="$_state_repo_dir"
    else
      repo_dir="$(_resolve_repo_dir_for_state)"
    fi
  fi
  local default_tag=""
  default_tag="$(default_image_tag "$repo_dir")"
  if [ -n "$default_tag" ]; then
    print_info "Using container image tag ($(default_image_tag_label "$repo_dir")): ${C_BOLD}${default_tag}${C_RESET}"
    printf -v "$dest_var" '%s' "$default_tag"
    return 0
  fi
  if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
    print_error "--image-tag is required; use a validated release tag or full commit SHA."
    return 1
  fi
  local prompted_tag=""
  while true; do
    prompt_read "Container image tag (validated release tag or full commit SHA)" \
      prompted_tag "" false ""
    if validate_immutable_ref "$prompted_tag"; then
      break
    fi
  done
  printf -v "$dest_var" '%s' "$prompted_tag"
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

write_env_var() {
  local destination="$1"
  local var_name="$2"
  local var_value="$3"
  # No `export`: install.env is a conventional dotenv, and install.sh loads it
  # with `set -a` so the keyword would be redundant. %q still does the quoting,
  # so a value with spaces or a quote survives the round trip.
  printf '%s=%q\n' "$var_name" "$var_value" >> "$destination"
}

# Credentials follow PERSIST_SECRETS_ON_DISK: false keeps them out of every
# file the installer writes. They still travel to Terraform for this run as
# TF_VAR_*, and later runs recover them from the live 'platform-agent-secrets'
# Secret (see write_tfvars_from_state).
write_secret_env_var() {
  local destination="$1"
  local var_name="$2"
  local var_value="$3"
  if [ -z "$var_value" ]; then
    return 0
  fi
  if is_truthy "${PERSIST_SECRETS_ON_DISK:-$DEFAULT_PERSIST_SECRETS_ON_DISK}"; then
    write_env_var "$destination" "$var_name" "$var_value"
  fi
}

# Create install.env from what this run resolved, but ONLY when there is no
# file there. An operator who hand-authored one owns it: rewriting it would
# discard their comments and their formatting, and re-introduce the exact
# complaint against vars.sh -- a file the documentation tells you to edit and
# the next run overwrites.
#
# Called after write_tfvars_from_state so the API_SERVER_KEY it records is the
# one the install settled on: recovered from a live Secret when there was one,
# freshly minted only when there was not.
#
# Derived values are left out by construction. PROJECT_NUMBER and KMS_LOCATION
# are recomputed wherever they are used, and the cluster shape written here is
# the one the interview asked for, never the probed TFVARS_CLUSTER_MODE, which
# write_tfvars_from_state re-derives on every run.

# What install.env records for a set of keys, and whether it records them at
# all, from one evaluation of the file.
#
# Asks bash rather than parsing the file, because bash is the other reader and
# the only one whose answer matters: bootstrap_install_env sources install.env
# at startup and load_install_env again on every front door, into the
# environment every guard here compares against. A reader that parses the line
# instead has to reimplement the grammar bash applies to it -- assignment
# prefixes and command words, redirections, `&>`, comments, quoting, backslash
# escapes, parameter and command substitution, a reassignment later on the same
# line -- and stay right about all of it.
#
# Sourced inside a function, because that is where both live readers source it,
# and the scope changes the answer. `declare -x K=true` is a global at the top
# level of a script and a local inside a function, so a top-level reader hands
# back `true` for a line whose value dies with bootstrap_install_env's return
# and never reaches write_tfvars_from_state. Matching the scope is what makes
# "what the file records" mean "what a run that does not already hold the key
# reads back from it" -- which is the question the guards ask, because the run
# they warn about is a later one from a shell nobody here can see. It is not
# "what this run read": see the `unset` paragraph below for the one class where
# those two come apart.
#
# Set-ness travels with the value, so no caller needs a presence test of its
# own. A `grep -E "^[[:space:]]*(export[[:space:]]+)?${key}="` beside this is
# the second parser the function exists to remove, and the two disagree on
# every spelling the pattern does not know -- `declare -x K=v`, `readonly K=v`,
# the second assignment on one `export` -- which is how a file recording
# exactly the flagged value earns "records no K".
#
# One evaluation for all of them, because the file is shell and a line may run
# a command: a key whose value is a command substitution fetching a secret is
# a network round-trip per evaluation, and the interview guard alone asks
# about twenty-three keys. Answers stay cached until the file changes. A
# caller reading through a command substitution primes the cache in a subshell
# that then exits, so the callers that read several keys prime here first, in
# their own shell, and their reads land warm.
#
# `unset` each key first, so a value coming back means the *file* assigned it.
# Without that the caller's own exported ENABLE_DRIFT_DETECTOR would read back
# as a recorded line, which is the one distinction the drift guard exists to
# make. The rest of the environment is inherited on purpose: a file recording
# `K=$OTHER` assigns whatever the real sourcing will assign, so the reader has
# to see the same shell the install runs in.
#
# That `unset` is the one place this reader and the live ones part company, and
# the class is `: ${K:=v}` and `K=${K:-v}`: the expansion fires here, where the
# key was just unset, and does not fire in an install whose shell exports the
# key already. The reader then reports `v` where this run read the export. It
# is still the right answer to the question the guards ask -- a later run from
# a shell without the export does get `v` -- but it is not what this run read,
# and a guard comparing the two announces a divergence this shell does not
# have. Kept rather than dropped: without the `unset` an exported key is
# indistinguishable from a recorded line, which is the defect this guard exists
# to catch, and answering both questions needs two evaluations and a caller
# that knows which it wants. Pinned by
# test_the_reader_and_the_install_diverge_on_a_default_assignment in
# tests/test_install_script.py, and the recorded-spellings list next to
# test_a_spelling_only_bash_sees_still_counts_as_recorded leaves `:=` out
# rather than certifying an agreement that is not there.
#
# A subshell of this shell, then, and not a `bash -c` child, which inherits
# only what is exported. install.defaults.env is sourced without `set -a`
# (see the block above `main`), so every `DEFAULT_*` is one of this shell's
# unexported variables and a child process cannot see any of them. A file
# spelled `ENABLE_GVISOR=$DEFAULT_ENABLE_GVISOR` -- admitted, because the file
# is shell -- then assigns `true` on the live path and empty in a child, and
# the interview guard reports drift on every interactive run against a file
# that agrees with the install.
#
# Executing the file is not a new exposure. The real shell sources it at
# startup and every front door sources it again; a throwaway subshell that
# reads keys back is strictly less than either.
#
# `%q` so a value carrying a newline still arrives as one line the caller can
# eval, and `>/dev/null 2>&1` keeps a chatty file out of the caller's output.
read_recorded_install_env_values() {
  local file="${1:-}"
  shift || true
  [ -n "$file" ] && [ -f "$file" ] && [ "$#" -gt 0 ] || return 0

  if [ "$RECORDED_INSTALL_ENV_FILE" != "$file" ]; then
    local stale
    for stale in $RECORDED_INSTALL_ENV_KEYS; do
      unset "${RECORDED_VALUE_PREFIX}${stale}" "${RECORDED_SET_PREFIX}${stale}"
    done
    RECORDED_INSTALL_ENV_KEYS=""
    RECORDED_INSTALL_ENV_FILE="$file"
  fi

  local key slot
  local pending=()
  for key in "$@"; do
    slot="${RECORDED_SET_PREFIX}${key}"
    [ -n "${!slot-}" ] || pending+=("$key")
  done
  [ "${#pending[@]}" -gt 0 ] || return 0

  # The sourcing below runs under `set +u`, and the unset above is why. A file
  # line that expands a requested key before assigning it -- K="$K,extra" --
  # finds it unbound here and nowhere else: the live readers do not unset, so
  # that line is answered by whatever the calling shell exports and the install
  # carries on. Left under -u the assignment fails, the key stays unset, and the
  # guard tells the operator the file records no K while the install is using
  # the K it records. Unbound expands empty now, which is what the file assigns
  # when nothing exports the key -- the question the unset was asked.
  #
  # The comment lives out here rather than beside the `set +u`: bash 3.2
  # mis-scans some comment text inside a command substitution and swallows the
  # rest of the file into it, with `bash -n` and shellcheck both clean.
  eval "$(
    {
      # set -E propagates this script's ERR trap into the subshell, where a
      # line of the file that exits non-zero would print an abort banner.
      trap - ERR
      # The keys as positional parameters, so the loop below survives a file
      # that assigns to `key` or `pending` -- both of which are this
      # function's locals and therefore visible here, unlike in a child.
      set -- "${pending[@]}"
      # `|| true`: unsetting a name the script made readonly fails, and the
      # remaining keys still have answers owed to them.
      for key in "$@"; do unset "$key" 2>/dev/null || true; done
      source_as_the_install_does() {
        set -a
        set +u
        # shellcheck disable=SC1090
        . "$1" >/dev/null 2>&1 || true
        set -u
        set +a
      }
      source_as_the_install_does "$file"
      for key in "$@"; do
        if [ -n "${!key+x}" ]; then
          printf "%s%s=1\n" "$RECORDED_SET_PREFIX" "$key"
          printf "%s%s=%q\n" "$RECORDED_VALUE_PREFIX" "$key" "${!key}"
        else
          printf "%s%s=0\n" "$RECORDED_SET_PREFIX" "$key"
          printf "%s%s=\n" "$RECORDED_VALUE_PREFIX" "$key"
        fi
      done
    } 2>/dev/null || true
  )"
  RECORDED_INSTALL_ENV_KEYS="${RECORDED_INSTALL_ENV_KEYS}${RECORDED_INSTALL_ENV_KEYS:+ }${pending[*]}"
}

# The value install.env records for one key, empty when it records none.
#
# Always returns 0. A `return 1` for "no such key" would be the natural
# signature and is the wrong one here: this is called from a command
# substitution, `set -E` propagates the ERR trap into that subshell, and the
# trap fires on the non-zero return before the caller's `||` is ever consulted
# -- printing an abort banner per absent key. install_env_records_key is the
# presence test, and it is safe because `if` suppresses the trap.
recorded_install_env_value() {
  local file="${1:-}" key="${2:-}"
  [ -n "$file" ] && [ -f "$file" ] && [ -n "$key" ] || return 0
  read_recorded_install_env_values "$file" "$key"
  local slot="${RECORDED_VALUE_PREFIX}${key}"
  printf "%s" "${!slot-}"
}

# Whether install.env assigns the key at all, told apart from assigning it
# empty, by the same evaluation that reads the value.
install_env_records_key() {
  local file="${1:-}" key="${2:-}"
  [ -n "$file" ] && [ -f "$file" ] && [ -n "$key" ] || return 1
  read_recorded_install_env_values "$file" "$key"
  local slot="${RECORDED_SET_PREFIX}${key}"
  [ "${!slot-0}" = "1" ]
}

# Say so when an interactive answer changed something the file still records
# differently.
#
# install.env is an input: install.sh creates one when there is none and writes
# to it only as scripts/installer/README.md ("install.env") lists. The interview, though, still runs in full on every interactive
# invocation, and its answers go straight into the environment
# write_tfvars_from_state reads. So an operator who answers "None" at the chat
# menu gets the Pub/Sub topic destroyed by this apply and re-created by the
# next run, because the file still says the integration is on. Nothing else
# tells them: "Kept your install configuration" reads as reassurance, and the
# Day-2 menu's Save & Apply is the path that writes a changed key back (the
# GitOps keys aside: see scripts/installer/README.md, "install.env").
#
# A warning rather than a write, deliberately. Making install.sh persist here
# would contradict the contract stated in install.env.example, INSTALL.md and
# the chart's CI story -- #1117 renders this file on an ephemeral runner and
# needs the installer not to rewrite it. Naming the drift costs nothing
# and leaves the decision where it belongs. The writes install.sh does make
# are narrower: a chat key the file does not assign,
# appended from a chat flag, with the settings a chat toggle recorded
# true brings (record_flags_into_install_env); and the GitOps keys
# (record_gitops_forge_keys, record_github_gitops_keys). It changes no other key
# the file sets.
#
# The list is the interview's own settings, not everything the file holds:
# IMAGE_TAG and the recovered secrets legitimately differ on a normal run and
# would make this noise. Keep it in step with the interview.
warn_unrecorded_interview_answers() {
  local file="${1:-}"
  [ -n "$file" ] && [ -f "$file" ] || return 0
  # A non-interactive run answered no prompt, so the drift this names (an
  # answer typed at the interview) cannot happen there. A flag can still beat
  # the file on such a run: the chat flags are refused, or queued for the
  # record, before this runs (check_flags_against_install_env), and the other
  # keys in the list below that have a flag (--model-max-tokens, --memory,
  # --permission-set and the rest) still apply for one run with no warning on a
  # non-interactive run.
  [ "$PARAM_NON_INTERACTIVE" != "true" ] || return 0
  has_controlling_tty || return 0
  [ "$PARAM_DRY_RUN" != "true" ] || return 0

  # A key the file does not carry is not drift: it inherits the default, and
  # warning about every unset key would bury the ones that matter.
  #
  # Two rules decide what belongs in this list, and getting either wrong makes
  # an entry inert rather than loud:
  #
  #   1. The setting must have an interview question. ENABLE_GKE_BACKUP_PLAN and
  #      GVISOR_POOL_NAME are deliberately kept out of the export block below
  #      precisely because nothing asks about them, so they cannot drift and
  #      listing them here would only ever compare a value against itself.
  #   2. The answer must be readable under the key's own name. Most of the
  #      interview re-exports into exactly that name, but MEMORY does not: its
  #      answer lands in PARAM_MEMORY and in MEMORY_PROVIDER, and MEMORY itself
  #      still holds whatever install.env set at startup. Comparing `$MEMORY`
  #      would therefore always find them equal and never report the one case
  #      that matters most -- switching to Hindsight, getting it provisioned,
  #      and having the next run derive multiuser_memory from the unchanged file
  #      and tear the Hindsight API and its Postgres back down.
  local key recorded current drifted=""
  local interview_keys=(GOOGLE_CHAT_ENABLED GOOGLE_CHAT_HOME_CHANNEL SLACK_ENABLED ALLOWED_USERS SLACK_ALLOWED_USERS
    SLACK_BOT_TOKEN SLACK_APP_TOKEN SLACK_HOME_CHANNEL SLACK_HOME_CHANNEL_NAME
    CHAT_PROJECT_ID CHAT_TOPIC_NAME CHAT_SUB_NAME MODEL_PROVIDER MODEL_DEFAULT_NAME MODEL_MAX_TOKENS PLATFORM_AGENT_PERMISSION_SET
    OPENAI_COMPATIBLE_API_BASE OPENAI_COMPATIBLE_TARGET_PORT OPENAI_COMPATIBLE_EGRESS_CIDRS OPENAI_COMPATIBLE_CA_SECRET_NAME
    LITELLM_ENV_SECRET_NAME PLATFORM_AGENT_CUSTOM_ROLES ENABLE_GVISOR HERMES_DASHBOARD_ENABLED MEMORY
    USER_PROFILE_ENABLED ENABLE_STOCKOUT_INVESTIGATOR GITOPS_ORG GITOPS_REPO GITHUB_APP_ID GITOPS_FORGE GITOPS_HOST GITLAB_TOKEN_SECRET GITOPS_CA_SECRET
    GITOPS_IDENTITY)
  # One evaluation of the file for the whole list, in this shell, so the reads
  # below land on the cache instead of re-running whatever the file's lines run.
  read_recorded_install_env_values "$file" "${interview_keys[@]}"
  # A file written for another provider never records the OPENAI_COMPATIBLE_*
  # keys (bootstrap_install_env_file writes them for openai_compatible only),
  # so a switch to it must name them anyway: without them the next run stops in
  # validate_openai_compatible_inputs, contradicting the remedy printed here.
  local switched_to_openai_compatible=false
  if [ "${MODEL_PROVIDER:-}" = "openai_compatible" ] && install_env_records_key "$file" MODEL_PROVIDER &&
    [ "$(recorded_install_env_value "$file" MODEL_PROVIDER)" != "openai_compatible" ]; then
    switched_to_openai_compatible=true
  fi
  for key in "${interview_keys[@]}"; do
    if ! install_env_records_key "$file" "$key"; then
      if [ "$switched_to_openai_compatible" = "true" ] && [[ "$key" == OPENAI_COMPATIBLE_* ]]; then
        drifted="${drifted}${drifted:+ }${key}"
      elif [ "$key" = "ENABLE_STOCKOUT_INVESTIGATOR" ] && [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED:-false}" != "true" ] && [ "${STOCKOUT_DRIFT_WARNED_IN_BOOTSTRAP:-false}" != "true" ]; then
        # An install.env written before this key existed resolves absent
        # ENABLE_STOCKOUT_INVESTIGATOR as false in write_tfvars_from_state,
        # unless the calling shell still exports ENABLE_STOCKOUT_INVESTIGATOR=true.
        if is_truthy "${ENABLE_STOCKOUT_INVESTIGATOR:-false}" || { [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_INTERACTIVE:-false}" = "true" ] && is_truthy "${SHELL_ENABLE_STOCKOUT_INVESTIGATOR:-false}"; }; then
          drifted="${drifted}${drifted:+ }${key}"
        fi
      fi
      continue
    fi
    if [ "$key" = "ENABLE_STOCKOUT_INVESTIGATOR" ] && { [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED:-false}" = "true" ] || [ "${STOCKOUT_DRIFT_WARNED_IN_BOOTSTRAP:-false}" = "true" ]; }; then
      # CLI flag or shell-export disagreement is already reported by warn_flag_beats_unrecorded_file_value.
      continue
    fi
    recorded="$(recorded_install_env_value "$file" "$key")"
    case "$key" in
      MEMORY) current="${PARAM_MEMORY:-}" ;;
      *) current="${!key:-}" ;;
    esac
    if [ "$key" = "ENABLE_STOCKOUT_INVESTIGATOR" ]; then
      # An empty recorded line resolves to DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR (false),
      # matching write_tfvars_from_state rather than diverging from interactive No.
      [ -n "$recorded" ] || recorded="${DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR:-false}"
      local recorded_bool="false" current_bool="false"
      is_truthy "$recorded" && recorded_bool="true"
      is_truthy "$current" && current_bool="true"
      [ "$recorded_bool" != "$current_bool" ] || continue
    else
      [ "$recorded" != "$current" ] || continue
    fi
    # The GitHub GitOps keys follow the answer when the run commits
    # (record_github_gitops_keys), so they are not drift to report.
    case "$key" in
      GITOPS_ORG | GITOPS_REPO | GITHUB_APP_ID)
        if [ "${GITOPS_FORGE:-github}" = "github" ] && [ -n "${GITOPS_ORG:-}" ] &&
          [ -n "${GITOPS_REPO:-}" ] && [ -n "${GITHUB_APP_ID:-}" ]; then
          continue
        fi
        ;;
    esac
    drifted="${drifted}${drifted:+ }${key}"
  done
  [ -n "$drifted" ] || return 0

  print_warning "This run applied answers that ${file} does not record."
  print_info "install.env is an input: install.sh changes only the keys scripts/installer/README.md (\"install.env\") lists, and these are not among them."
  print_info "The next run -- or upgrade.sh, or the Day-2 menu -- regenerates from"
  print_info "the file, which will revert what you just changed. Update these keys:"
  for key in $drifted; do
    case "$key" in
      *TOKEN | *_KEY | *SECRET)
        print_info "  ${key}=<the value you entered>"
        ;;
      # Same indirection as the comparison above, for the same reason: printing
      # ${MEMORY} here would hand the operator the value they just changed away
      # from, which is worse than printing nothing.
      MEMORY)
        print_info "  MEMORY=${PARAM_MEMORY:-}"
        ;;
      *)
        print_info "  ${key}=${!key:-}"
        ;;
    esac
  done
  print_info "Or re-run './install.sh --menu' and use Save & Apply, which writes them for you."
}

# The one answer checked on every run, TTY or not, and unlike the interview
# answers above a missing line counts: an agent-driven install passes
# --accept-no-network-policy on the command line and never sees a prompt, and
# if the file does not record it, the next generator run -- upgrade.sh, the
# Day-2 menu -- emits accept_no_network_policy = false and the module refuses
# the plan for the very enforcement this install already accepted. Still a
# warning rather than a write, for the reasons warn_unrecorded_interview_answers
# gives.
note_unrecorded_network_policy_acceptance() {
  local file="${1:-}"
  [ -n "$file" ] && [ -f "$file" ] || return 0
  # The decision, not the flag: a flag passed against a cluster that already
  # enforces accepted nothing, and recording it would waive the module's check
  # for the life of the install.
  [ "${NETWORK_POLICY_ENFORCEMENT:-}" = "$NP_ENFORCEMENT_ABSENT_ACCEPTED" ] || return 0
  local recorded
  recorded="$(recorded_install_env_value "$file" ACCEPT_NO_NETWORK_POLICY 2>/dev/null || true)"
  ! is_truthy "${recorded:-false}" || return 0
  print_warning "This run installs without NetworkPolicy enforcement, and ${file} does not record it."
  print_info "Add ACCEPT_NO_NETWORK_POLICY=true to ${file}. upgrade.sh and the Day-2 menu regenerate from the file, and without the key the next apply is refused for the enforcement this install accepted."
}

# The converse, so the key retires: a file that still records
# ACCEPT_NO_NETWORK_POLICY=true once the cluster enforces -- confined later
# with --enable-network-policy, moved to Dataplane V2, or a created cluster
# under a copied install.env -- keeps every later upgrade.sh and Day-2 apply
# emitting accept_no_network_policy = true, and the module's postcondition,
# the one guard against policies going silently inert again, never fires for
# that install. Nothing rewrites install.env, so the operator is told once.
note_stale_network_policy_acceptance() {
  local file="${1:-}"
  [ -n "$file" ] && [ -f "$file" ] || return 0
  [ "$NETWORK_POLICY_STALE_ACCEPTANCE_NOTED" != "true" ] || return 0
  case "${NETWORK_POLICY_ENFORCEMENT:-}" in
    "$NP_ENFORCEMENT_ENFORCED" | "$NP_ENFORCEMENT_ENABLED_BY_INSTALL") ;;
    *) return 0 ;;
  esac
  local recorded
  recorded="$(recorded_install_env_value "$file" ACCEPT_NO_NETWORK_POLICY 2>/dev/null || true)"
  is_truthy "${recorded:-false}" || return 0
  NETWORK_POLICY_STALE_ACCEPTANCE_NOTED="true"
  print_warning "${file} records ACCEPT_NO_NETWORK_POLICY=true, but cluster '${CLUSTER_NAME:-}' enforces NetworkPolicy now."
  print_info "Remove that line. While it stays, every later upgrade.sh and Day-2 apply waives the check that would refuse this install if enforcement were ever lost again."
}

# A flag that beats install.env for a single run, against a file this installer
# will not rewrite. Says so, because the reversal is silent at both ends: the
# run that passes the flag looks like it took effect permanently, and the next
# run that omits it re-reads the file and quietly undoes the change.
#
# Only reachable on an existing install.env. A first install records both keys
# from the same PARAM_*, so there is nothing to warn about there.
#
# Fires on -y as well, unlike warn_unrecorded_interview_answers: that one skips
# non-interactive runs because their answers came from flags and the file, with
# no third source to surprise anyone. Here the flag IS the surprise, and headless
# is the route these flags were added for.
#
# Pass compare_as_bool=true for a key the rest of the pipeline reads through
# is_truthy, and both sides are then read the same way. Neither is canonical:
# install.env is hand-written and render_install_env.sh copies a GitHub variable
# in verbatim, so the recorded value can be True/yes/on/1 -- and the same PARAM_*
# is seeded from that value, so on a run that passes no flag the "flag value" is
# that spelling too. Comparing the two as strings reports a disagreement that
# does not exist, and the operator gets the destructive consequence line for a
# reversal that cannot happen: the next run re-reads True, is_truthy accepts it,
# and nothing changes. NAMESPACE is a string and keeps the literal comparison --
# `true` is a legal namespace name, and reading a recorded `yes` against a
# flagged `true` as agreement would drop a warning about a release moving.
#
# repeat_on names the routes that accept the flag: --agent-namespace is taken
# by install.sh, upgrade.sh and --menu; --enable-gke-backup-plan is install.sh-only.
#
# Pass empty_is_unrecorded=true for a key the generator resolves against a
# shipped default that is true. write_tfvars_from_state reads every boolean as
# ${KEY:-<default>}, so a bare `ENABLE_DRIFT_DETECTOR=` line provisions on the
# next run exactly as a silent file does -- while is_truthy below reads that
# same "" as off and returns before printing. The two readers would then
# disagree about what an empty value means, and the one shape the turning-off
# warning exists for is the shape it cannot see. Only a key whose default is
# true is affected, which is why this is opt-in: for a default-false key an
# empty line really does resolve to off, and the comparison is already right.
# The "records no KEY" wording the else branch prints is accurate for it --
# the line is there, the value is not, and "Set KEY=... in install.env" is
# still the remedy.
warn_flag_beats_unrecorded_file_value() {
  local file="$1" key="$2" flag="$3" value="$4" consequence="$5" compare_as_bool="${6:-false}" repeat_on="${7:-every later install.sh run}" empty_is_unrecorded="${8:-false}"
  [ -n "$value" ] || return 0
  local recorded="" file_records_key="false"
  if install_env_records_key "$file" "$key"; then
    recorded="$(recorded_install_env_value "$file" "$key")"
    if [ "$empty_is_unrecorded" != "true" ] || [ -n "$recorded" ]; then
      file_records_key="true"
    fi
  fi
  if [ "$file_records_key" = "true" ]; then
    if [ "$compare_as_bool" = "true" ]; then
      if is_truthy "$recorded"; then
        is_truthy "$value" && return 0
      else
        ! is_truthy "$value" && return 0
      fi
    else
      [ "$recorded" != "$value" ] || return 0
    fi
    print_warning "${flag}=${value} applies to this run only: ${file} records ${key}=${recorded}."
  else
    print_warning "${flag}=${value} applies to this run only: ${file} records no ${key}."
  fi
  print_info "$consequence"
  # The bare form of a boolean flag means true (flag_bool_value), so "repeat
  # --enable-drift-detector" told an operator who typed --enable-drift-detector=false
  # to do the opposite of what they chose -- following it would re-provision
  # the ingress the run they were warned about had just dropped, and the file
  # still recording true would leave the guard silent about that. Render the
  # value for a boolean whose chosen value is not true.
  #
  # Only for a boolean. A list flag's value is space-separated, so
  # "--scope-projects=a b c" would not paste back as one argument, and the
  # first remedy on this line already carries the value for it.
  #
  # `=false`, not the value as spelled. is_truthy reads `no`, `0`, `off` and
  # `False` as off, and an exported ENABLE_GKE_BACKUP_PLAN=no arrives here
  # verbatim -- but validate_bool_flag_value accepts only the literals `true`
  # and `false`, so pasting the spelling back would print a remedy the
  # installer rejects. The warning line above already carries what was given;
  # this line has to be runnable.
  local repeat_flag="$flag"
  if [ "$compare_as_bool" = "true" ] && ! is_truthy "$value"; then
    repeat_flag="${flag}=false"
  fi
  # %q, because the scope keys are the first list-valued values through here and
  # a space-separated one printed bare would not paste back as one assignment.
  print_info "Set ${key}=$(printf '%q' "$value") in ${file}, or repeat ${repeat_flag} on ${repeat_on}."
}

# The GitHub GitOps keys this run applies and install.env does not assign:
# appended when the run commits to the apply, as record_flags_into_install_env
# appends a chat flag's key. upgrade.sh renders from the file alone, so GitOps
# configured with --gitops-org, --gitops-repo and --github-app-id and never
# recorded was rendered off by the next full upgrade, which planned to
# destroy the token minter (#3075). The minter's key ring, key and GSA names go
# the same way, and the minter key the install shares on purpose: a new
# install's names are derived from its cluster, not defaulted (#3504). A key
# the file lacks is appended, and one
# it records with a different value is replaced (that line only), since this
# apply is about to use the new value and the next upgrade would otherwise put
# the old one back. --github-pem-path never is (the key lives in Cloud KMS once
# imported). Run where the run commits: the apply, and the --generate-only
# handoff, whose lifecycle.sh apply renders these keys. A declined run leaves
# the file as it was. (record_gitops_forge_keys stays apply-only: a forge
# switch is previewed with --generate-only before it is made.)
record_github_gitops_keys() {
  local file="$1" key value
  [ -f "$file" ] || return 0
  [ "${PARAM_DRY_RUN:-false}" = "true" ] && return 0
  [ "${GITOPS_FORGE:-github}" = "github" ] || return 0
  [ -n "${GITOPS_ORG:-}" ] && [ -n "${GITOPS_REPO:-}" ] && [ -n "${GITHUB_APP_ID:-}" ] || return 0
  local tmp keys=(GITOPS_ORG GITOPS_REPO GITHUB_APP_ID)
  # The minter's names too (#3504): a new install's are derived from its
  # cluster rather than defaulted, so a file that doesn't record them would
  # send the next upgrade.sh back to the project-wide names. And the key it
  # shares on purpose, when it does.
  for key in KMS_KEYRING KMS_KEY GITHUB_MINTER_GSA_NAME GITHUB_MINTER_KSA_NAME MINTER_SHARED_KEY; do
    [ -n "${!key:-}" ] && keys+=("$key")
  done
  for key in "${keys[@]}"; do
    value="${!key}"
    # Read afresh for each key: a rewrite below drops a whole line, and a line
    # that assigned two of these keys takes both with it.
    RECORDED_INSTALL_ENV_FILE=""
    if install_env_records_key "$file" "$key"; then
      [ "$(recorded_install_env_value "$file" "$key")" != "$value" ] || continue
      tmp="${file}.tmp.$$"
      ( umask 077; : >"$tmp" )
      grep -E -v "^[[:space:]]*(export[[:space:]]+)?${key}=" "$file" >"$tmp" || true
      write_env_var "$tmp" "$key" "$value"
      chmod 600 "$tmp" 2>/dev/null || true
      mv "$tmp" "$file"
      print_info "Updated ${key}=$(printf '%q' "$value") in ${file} to the value this run applies, so upgrade.sh keeps it."
    else
      # A last line with no newline would run into the appended assignment.
      if [ -s "$file" ] && [ -n "$(tail -c 1 "$file")" ]; then
        printf '\n' >> "$file"
      fi
      write_env_var "$file" "$key" "$value"
      print_info "Recorded ${key}=$(printf '%q' "$value") in ${file}, which assigned no ${key}, so upgrade.sh keeps it."
    fi
  done
  # The cache read_recorded_install_env_values keeps is keyed by path, and the
  # file just changed under it.
  RECORDED_INSTALL_ENV_FILE=""
}

# One of the two GitOps exceptions to "an existing install.env is never
# rewritten" (record_github_gitops_keys above is the other): the GitOps forge.
# upgrade.sh and the Day-2 menu render from the file alone, so a forge this
# run chose and the file does not record would be reverted by the next of
# them -- the alias back in the CR, the GitLab or GitHub Enterprise Server
# forge gone, nothing saying why. A GitHub Enterprise Server is a forge of its
# own here: the github forge at a host. So when the file's forge or GitHub
# host differs from this run's, or this run's forge is GitLab, or the CA
# Secret changed, the forge keys and the repository coordinates they
# qualify are rewritten in place (those lines only; every other line is kept
# as written). The token and its source are never among them.
record_gitops_forge_keys() {
  local file="$1"
  [ -f "$file" ] || return 0
  [ "${PARAM_DRY_RUN:-false}" = "true" ] && return 0
  local current="${GITOPS_FORGE:-github}" recorded=""
  read_recorded_install_env_values "$file" GITOPS_FORGE GITOPS_HOST GITOPS_CA_SECRET
  if install_env_records_key "$file" GITOPS_FORGE; then
    recorded="$(recorded_install_env_value "$file" GITOPS_FORGE)"
  fi
  [ -z "$recorded" ] && recorded="github"
  # The GitHub host: empty for github.com, which records no forge keys.
  local current_host="" recorded_host=""
  [ "$current" = "github" ] && current_host="${GITOPS_HOST:-}"
  [ "$recorded" = "github" ] && recorded_host="$(recorded_install_env_value "$file" GITOPS_HOST)"
  if [ "$current" = "github" ] && [ "$recorded" = "github" ]; then
    [ "$current_host" = "$recorded_host" ] &&
      [ "$(recorded_install_env_value "$file" GITOPS_CA_SECRET)" = "${GITOPS_CA_SECRET:-}" ] &&
      return 0
  fi
  if [ "$recorded" = "$current" ] && gitops_forge_uses_token "$current"; then
    read_recorded_install_env_values "$file" GITOPS_HOST GITLAB_TOKEN_SECRET GITOPS_REPO GITOPS_CA_SECRET GITOPS_IDENTITY
    if [ "$(recorded_install_env_value "$file" GITOPS_HOST)" = "${GITOPS_HOST:-}" ] &&
      [ "$(recorded_install_env_value "$file" GITLAB_TOKEN_SECRET)" = "${GITLAB_TOKEN_SECRET:-$(default_gitops_token_secret "$current")}" ] &&
      [ "$(recorded_install_env_value "$file" GITOPS_REPO)" = "${GITOPS_REPO:-}" ] &&
      [ "$(recorded_install_env_value "$file" GITOPS_CA_SECRET)" = "${GITOPS_CA_SECRET:-}" ] &&
      [ "$(recorded_install_env_value "$file" GITOPS_IDENTITY)" = "${GITOPS_IDENTITY:-}" ]; then
      return 0
    fi
  fi
  # GITHUB_APP_ID with them: left in a file that now records GitLab, the next
  # run's validator would refuse the pair. GITHUB_PEM_PATH too: a GitLab
  # install has no App. The GitHub branch below writes it back.
  local keys=(GITOPS_FORGE GITOPS_HOST GITLAB_TOKEN_SECRET GITOPS_CA_SECRET GITOPS_IDENTITY GITOPS_ORG GITOPS_REPO GITHUB_APP_ID GITHUB_PEM_PATH
    GITOPS_SWITCH_FROM_FORGE GITOPS_SWITCH_FROM_SECRET)
  # The App's KMS key too, on GitHub: an App belongs to one GitHub host, so a
  # switch of host names the new App's key (--kms-key), and the next
  # upgrade.sh must render that key and not the old App's.
  [ "$current" = "github" ] && keys+=(KMS_KEYRING KMS_KEY MINTER_SHARED_KEY)
  local tmp="${file}.tmp.$$"
  ( umask 077; : >"$tmp" )
  grep -E -v "^[[:space:]]*(export[[:space:]]+)?($(IFS='|'; echo "${keys[*]}"))=" "$file" >"$tmp" || true
  local label="$current"
  if gitops_forge_uses_token "$current"; then
    write_env_var "$tmp" GITOPS_FORGE "$current"
    write_env_var "$tmp" GITOPS_HOST "${GITOPS_HOST:-}"
    write_env_var "$tmp" GITLAB_TOKEN_SECRET "${GITLAB_TOKEN_SECRET:-$(default_gitops_token_secret "$current")}"
    write_env_var "$tmp" GITOPS_CA_SECRET "${GITOPS_CA_SECRET:-}"
    write_env_var "$tmp" GITOPS_REPO "${GITOPS_REPO:-}"
    # Only a Bitbucket forge reads an identity, so only it records one.
    if [ -n "${GITOPS_IDENTITY:-}" ]; then
      write_env_var "$tmp" GITOPS_IDENTITY "${GITOPS_IDENTITY}"
    fi
    # A switch between two forges with a token stays pending until the new
    # token is stored (clear_gitops_pending_switch), so a run that stops
    # before that still knows which forge's tokens the Secret holds.
    if [ -n "${PARAM_GITOPS_SWITCH_FROM:-}" ]; then
      write_env_var "$tmp" GITOPS_SWITCH_FROM_FORGE "${PARAM_GITOPS_SWITCH_FROM}"
      write_env_var "$tmp" GITOPS_SWITCH_FROM_SECRET "${PARAM_GITOPS_OLD_TOKEN_SECRET:-}"
    fi
  else
    if [ -n "$current_host" ]; then
      label="GitHub Enterprise Server ${current_host}"
      write_env_var "$tmp" GITOPS_FORGE "github"
      write_env_var "$tmp" GITOPS_HOST "$current_host"
      write_env_var "$tmp" GITOPS_CA_SECRET "${GITOPS_CA_SECRET:-}"
    fi
    write_env_var "$tmp" GITOPS_ORG "${GITOPS_ORG:-}"
    write_env_var "$tmp" GITOPS_REPO "${GITOPS_REPO:-}"
    write_env_var "$tmp" GITHUB_APP_ID "${GITHUB_APP_ID:-}"
    write_env_var "$tmp" KMS_KEYRING "${KMS_KEYRING:-}"
    write_env_var "$tmp" KMS_KEY "${KMS_KEY:-}"
    # A minter key this install shares on purpose (#3504), kept beside its names.
    if [ -n "${MINTER_SHARED_KEY:-}" ]; then
      write_env_var "$tmp" MINTER_SHARED_KEY "${MINTER_SHARED_KEY}"
    fi
    # The path of the App's private key, never the key: the path this run
    # uses (--github-pem-path, the PEM prompt, or the path install.env
    # recorded). A rewrite of the forge keys must not drop a key the operator
    # keeps: a later run reads the path from here when it must import the key
    # again, for example after the KMS key version is disabled. Written only
    # when set, so a file that recorded none gets no empty line.
    if [ -n "${GITHUB_PEM_PATH:-}" ]; then
      write_env_var "$tmp" GITHUB_PEM_PATH "$GITHUB_PEM_PATH"
    fi
  fi
  chmod 600 "$tmp" 2>/dev/null || true
  mv "$tmp" "$file"
  print_info "Recorded the GitOps forge (${label}) and its repository in ${file}, so upgrade.sh renders the same forge."
  # The recorded-value cache read the file before this rewrite.
  RECORDED_INSTALL_ENV_FILE=""
}

# The chat flags are held to install.env rather than warned about. Each of them
# configures something upgrade.sh renders from the file alone, and upgrade.sh
# takes none of them, so one that beat the file for a single run would be undone
# by the next upgrade with no one told: a Slack relay switched off, a home
# channel or an allowlist put back. So against an existing install.env:
#
#   - a flag that disagrees with the key the file assigns is refused before
#     anything is applied, naming the file and the key;
#   - a flag whose key the file does not assign at all (a hand-written file, or
#     one copied from install.env.example with the line commented out) has
#     nothing to disagree with, and the value the run applies is appended to
#     the file once the run commits, so upgrade.sh renders what is running;
#     a toggle recorded true brings the integration's other settings the file
#     lacks, the allowlist first among them, since an empty one admits everyone;
#   - a flag that agrees changes nothing.
#
# Credentials are the exception to the second rule: a Slack token the file does
# not carry is never written there, because its home is the live Secret, which
# write_tfvars_from_state recovers it from on every later run, and
# PERSIST_SECRETS_ON_DISK=false keeps credentials out of every file. A token the
# file does carry is still held to it, since the file's copy is the one a later
# run renders.
#
# A file the installer created assigns every one of these keys but the tokens,
# so on such a file nothing is ever appended; only a refusal or a no-op can
# follow. --chat-sub-name is left out: the subscription name is read back from
# Terraform state, which outranks both the flag and the file on a running
# install (write_tfvars_from_state). The same holds for an
# install.env rendered for CI from a full set of variables. A rendered file
# that omits a key gets the key appended, on the runner that owns the file.

# The keys an integration renders beside its toggle, recorded with a toggle
# recorded true where the file lacks them (record_flags_into_install_env). Not
# the tokens, whose home is the live Secret, and not CHAT_SUB_NAME, which a
# running install reads from Terraform state.
install_env_toggle_companions() {
  case "${1:-}" in
    SLACK_ENABLED) printf '%s' "SLACK_ALLOWED_USERS SLACK_HOME_CHANNEL SLACK_HOME_CHANNEL_NAME SLACK_HOME_CHANNEL_POLICY" ;;
    GOOGLE_CHAT_ENABLED) printf '%s' "ALLOWED_USERS CHAT_PROJECT_ID CHAT_MANAGE_PROJECT CHAT_TOPIC_NAME GOOGLE_CHAT_HOME_CHANNEL GOOGLE_CHAT_HOME_CHANNEL_POLICY GOOGLE_CHAT_MODE" ;;
    *) ;;
  esac
}

# A chat flag this run typed, noted for check_flags_against_install_env. Its
# value is read from the PARAM_* at check time, so a flag given twice is checked
# at the value that won.
note_install_env_flag() {
  local key="$1" flag="$2" kind="$3" param="$4" default_var="${5:-}"
  case $'\n'"$INSTALL_ENV_FLAGS_TYPED" in
    *$'\n'"${key}|"*) return 0 ;;
  esac
  INSTALL_ENV_FLAGS_TYPED="${INSTALL_ENV_FLAGS_TYPED}${key}|${flag}|${kind}|${param}|${default_var}"$'\n'
}

# One flag against the key an existing install.env records. Returns 1, having
# said why, when the two disagree; queues the key for
# record_flags_into_install_env when the file does not assign it. A key with a
# default that the file sets empty resolves to the default, as
# write_tfvars_from_state reads it, so that is the value compared; the chat
# strings pass no default, because for them empty is the value rendered.
# Needs installer_common.sh sourced.
check_flag_against_install_env() {
  local file="$1" key="$2" flag="$3" kind="$4" value="$5" default="${6:-}"
  [ -n "$file" ] && [ -f "$file" ] || return 0
  if ! install_env_records_key "$file" "$key"; then
    [ "$kind" != "$INSTALL_ENV_FLAG_KIND_CREDENTIAL" ] || return 0
    case " ${INSTALL_ENV_KEYS_TO_RECORD} " in
      *" ${key} "*) ;;
      *) INSTALL_ENV_KEYS_TO_RECORD="${INSTALL_ENV_KEYS_TO_RECORD}${INSTALL_ENV_KEYS_TO_RECORD:+ }${key}" ;;
    esac
    if [ "${PARAM_DRY_RUN:-false}" = "true" ]; then
      print_info "${file} assigns no ${key}; a run without --dry-run records the ${key} it applies there, from ${flag}."
      local companions
      companions="$(install_env_toggle_companions "$key")"
      if [ -n "$companions" ]; then
        print_info "If that is true, it also records the ${companions// /, } it applies, where ${file} assigns none."
      fi
    fi
    return 0
  fi
  local recorded recorded_shown
  recorded="$(recorded_install_env_value "$file" "$key")"
  recorded_shown="${key}=$(printf '%q' "$recorded")"
  if [ -z "$recorded" ] && [ -n "$default" ]; then
    recorded="$default"
    recorded_shown="${key} empty, which is ${default}"
  fi
  case "$kind" in
    "$INSTALL_ENV_FLAG_KIND_BOOL")
      if is_truthy "$recorded"; then
        if is_truthy "$value"; then return 0; fi
      else
        if ! is_truthy "$value"; then return 0; fi
      fi
      ;;
    "$INSTALL_ENV_FLAG_KIND_CREDENTIAL")
      # Empty is not a value, recorded or typed: the generator recovers an
      # empty credential from the live Secret, as it does a missing one. A
      # typed empty is a wrapper's unset variable (provision_environment.sh
      # passes --slack-bot-token="${SLACK_BOT_TOKEN:-}"), not a new token.
      [ -n "$recorded" ] || return 0
      [ -n "$value" ] || return 0
      [ "$recorded" != "$value" ] || return 0
      print_error "${flag} gives a different ${key} from the one ${file} records, so it would hold for this run only."
      print_info "The next install.sh run without the flag, and every upgrade.sh, renders the ${key} the file records."
      print_info "Replace ${key} in ${file} with the new value and re-run without ${flag}."
      return 1
      ;;
    "$INSTALL_ENV_FLAG_KIND_LIST")
      [ "$(hcl_csv_list "$recorded")" != "$(hcl_csv_list "$value")" ] || return 0
      ;;
    *)
      [ "$recorded" != "$value" ] || return 0
      ;;
  esac
  print_error "${flag}=$(printf '%q' "$value") disagrees with the install configuration, so it would hold for this run only: ${file} records ${recorded_shown}."
  print_info "The next install.sh run without the flag, and every upgrade.sh, renders from the file and goes back to it. install.sh records ${flag} only where install.env assigns no ${key}; it does not change a key the file assigns."
  local remedy
  remedy="Set ${key}=$(printf '%q' "$value") in ${file}"
  case " ${INSTALL_ENV_KEYS_THE_MENU_SAVES} " in
    *" ${key} "*) remedy="${remedy}, or change it with './install.sh --menu'" ;;
  esac
  remedy="${remedy}, and re-run without ${flag}"
  if [ "$key" = "SLACK_ENABLED" ] && is_truthy "$value"; then
    remedy="${remedy}, passing --slack-bot-token and --slack-app-token (or answering their prompts on an interactive run)"
  fi
  print_info "${remedy}."
  return 1
}

# Every chat flag this run typed, against an existing install.env. Each
# disagreement is named before the run stops, so one run lists them all.
check_flags_against_install_env() {
  local file="${INSTALL_ENV_FILE:-}" entry key flag kind param default_var default refused="false"
  [ -n "$INSTALL_ENV_FLAGS_TYPED" ] && [ -n "$file" ] && [ -f "$file" ] || return 0
  # Read into arrays before anything evaluates the file, which a here-string
  # still open on stdin would hand to any line of it that reads input.
  local entries=() keys=()
  while IFS= read -r entry; do
    if [ -n "$entry" ]; then
      entries+=("$entry")
      keys+=("${entry%%|*}")
    fi
  done <<< "$INSTALL_ENV_FLAGS_TYPED"
  # One evaluation of the file for every key, in this shell, so the reads
  # below land on the cache.
  read_recorded_install_env_values "$file" "${keys[@]}"
  for entry in "${entries[@]}"; do
    IFS='|' read -r key flag kind param default_var <<< "$entry"
    default=""
    [ -z "$default_var" ] || default="${!default_var-}"
    check_flag_against_install_env "$file" "$key" "$flag" "$kind" "${!param-}" "$default" || refused="true"
  done
  # A key to record into a file this run cannot write would fail at the record,
  # which sits after the existing-cluster changes; say so now instead.
  if [ -n "$INSTALL_ENV_KEYS_TO_RECORD" ] && [ "${PARAM_DRY_RUN:-false}" != "true" ] && [ ! -w "$file" ]; then
    print_error "${file} assigns no ${INSTALL_ENV_KEYS_TO_RECORD// /, }, which this run would record there, and it is not writable."
    print_info "Make it writable, or add the keys to it yourself, and re-run."
    refused="true"
  fi
  [ "$refused" = "false" ]
}

# The keys check_flags_against_install_env found install.env not to assign,
# appended with the value this run applies: the exported KEY that
# write_tfvars_from_state rendered, which on an interactive run is the
# interview's answer and not necessarily the flag. The one write install.sh
# makes to an install.env it did not create, and only of keys the file lacks,
# so nothing the operator wrote changes. main calls it on each route as the last
# step before the handoff or the apply, past the confirmation and every step
# that can stop the run, so a run refused, declined or failed before the apply,
# and a --dry-run, leave the file as it was. An apply that then fails has
# recorded what it was applying, which is what the next run should retry.
#
# Answering `n` at the step-11 confirmation records nothing. The pause message
# names a lifecycle.sh apply, but `n` is also the answer of an operator who saw
# something wrong in the summary and walked away, and a file that then records
# the integration on would have the next upgrade.sh provision what they
# declined. warn_install_env_keys_not_recorded names the lines instead.
#
# A toggle recorded true brings the settings of its integration that the file
# also lacks (install_env_toggle_companions), with the values this run applied
# to them. Without them the next upgrade.sh would render the integration on
# with an empty allowlist, which admits everyone, and with no home channel,
# when this run applied an allowlist the operator gave at the prompt or as an
# export. The file install.sh writes on a first install records the toggle and
# these keys together, and the Day-2 menu saves the Google Chat toggle with its
# allowlist, topic and home channel; the tokens are still never written.
record_flags_into_install_env() {
  local file="${INSTALL_ENV_FILE:-}" key value
  [ -n "$INSTALL_ENV_KEYS_TO_RECORD" ] && [ -n "$file" ] && [ -f "$file" ] || return 0
  resolve_install_env_record_keys "$file"
  # A last line with no newline would run into the appended assignment.
  if [ -s "$file" ] && [ -n "$(tail -c 1 "$file")" ]; then
    printf '\n' >> "$file"
  fi
  for key in $INSTALL_ENV_RECORD_KEYS; do
    value="${!key-}"
    write_env_var "$file" "$key" "$value"
    print_info "Recorded ${key}=$(printf '%q' "$value") in ${file}, which assigned no ${key}, so later runs and upgrade.sh render it."
  done
  INSTALL_ENV_KEYS_TO_RECORD=""
  # The cache read_recorded_install_env_values keeps is keyed by path, and the
  # file just changed under it.
  RECORDED_INSTALL_ENV_FILE=""
}

# The step-11 `n`: what record_flags_into_install_env would have appended, as
# the lines to append, so an operator who does go on to apply the tfvars by
# hand can make the file match first. Never a token: those are never queued.
warn_install_env_keys_not_recorded() {
  local file="${INSTALL_ENV_FILE:-}" key
  [ -n "$INSTALL_ENV_KEYS_TO_RECORD" ] && [ -n "$file" ] && [ -f "$file" ] || return 0
  resolve_install_env_record_keys "$file"
  print_warning "${file} assigns no ${INSTALL_ENV_RECORD_KEYS// /, }, and pausing here did not record them: a run abandoned at this prompt leaves the file as it was."
  print_info "If you go on to run lifecycle.sh apply by hand, first add these lines to ${file}, so a later upgrade.sh renders what you applied:"
  for key in $INSTALL_ENV_RECORD_KEYS; do
    printf '    %s=%q\n' "$key" "${!key-}"
  done
}

# The keys record_flags_into_install_env appends, in INSTALL_ENV_RECORD_KEYS:
# the queued ones, each toggle queued true followed by the companions the file
# lacks, and the toggles last. Computed in full before the first write, while
# the file still reads as the run found it. The toggles go last: a write that
# stops partway (Ctrl-C before the apply, a full disk) then leaves settings
# with the integration off, never the integration on with no allowlist, which
# admits everyone and which no re-run repairs, since the flag then agrees with
# the file.
resolve_install_env_record_keys() {
  local file="$1" key companion record_keys="" toggles=""
  # Every companion in one read of the file rather than one per key.
  # shellcheck disable=SC2046
  read_recorded_install_env_values "$file" $(install_env_toggle_companions SLACK_ENABLED) $(install_env_toggle_companions GOOGLE_CHAT_ENABLED)
  for key in $INSTALL_ENV_KEYS_TO_RECORD; do
    if [ -z "$(install_env_toggle_companions "$key")" ]; then
      record_keys="${record_keys}${record_keys:+ }${key}"
      continue
    fi
    toggles="${toggles}${toggles:+ }${key}"
    is_truthy "${!key-}" || continue
    for companion in $(install_env_toggle_companions "$key"); do
      case " ${record_keys} ${INSTALL_ENV_KEYS_TO_RECORD} " in
        *" ${companion} "*) continue ;;
      esac
      if ! install_env_records_key "$file" "$companion"; then
        record_keys="${record_keys}${record_keys:+ }${companion}"
      fi
    done
  done
  INSTALL_ENV_RECORD_KEYS="${record_keys}${record_keys:+${toggles:+ }}${toggles}"
}

bootstrap_install_env_file() {
  local destination="${1:-}" image_tag="${2:-}"
  [ -n "$destination" ] || return 0
  if [ -f "$destination" ]; then
    print_info "Kept your install configuration: ${destination}"
    # The flags check_flags_against_install_env queued: written only once
    # this run goes on to the apply or the handoff (record_flags_into_install_env).
    if [ -n "$INSTALL_ENV_KEYS_TO_RECORD" ] && [ "${PARAM_DRY_RUN:-false}" != "true" ]; then
      print_info "${destination} assigns no ${INSTALL_ENV_KEYS_TO_RECORD// /, }: the values this run applies to them are recorded there if it goes on to the apply or the handoff."
    fi
    # Resolve stockout flag/shell-export drift before warn_unrecorded_interview_answers
    # so STOCKOUT_DRIFT_WARNED_IN_BOOTSTRAP prevents duplicate warnings when both apply.
    STOCKOUT_DRIFT_WARNED_IN_BOOTSTRAP="false"
    local stockout_chosen="" stockout_recorded="" stockout_later="" stockout_restorer="" stockout_consequence="" stockout_source_label="--enable-stockout-investigator"
    if [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_INTERACTIVE:-false}" != "true" ]; then
      stockout_chosen="${PARAM_ENABLE_STOCKOUT_INVESTIGATOR:-}"
    fi
    if [ -n "$stockout_chosen" ]; then
      read_recorded_install_env_values "$destination" ENABLE_STOCKOUT_INVESTIGATOR
      stockout_recorded="$(recorded_install_env_value "$destination" ENABLE_STOCKOUT_INVESTIGATOR 2>/dev/null || true)"
      if install_env_records_key "$destination" ENABLE_STOCKOUT_INVESTIGATOR; then
        stockout_later="${stockout_recorded:-${DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR}}"
        stockout_restorer="$destination"
      elif [ -n "${SHELL_ENABLE_STOCKOUT_INVESTIGATOR:-}" ] && { { is_truthy "$stockout_chosen" && ! is_truthy "$SHELL_ENABLE_STOCKOUT_INVESTIGATOR"; } || { ! is_truthy "$stockout_chosen" && is_truthy "$SHELL_ENABLE_STOCKOUT_INVESTIGATOR"; }; }; then
        stockout_later="$SHELL_ENABLE_STOCKOUT_INVESTIGATOR"
        stockout_restorer="the ENABLE_STOCKOUT_INVESTIGATOR=${SHELL_ENABLE_STOCKOUT_INVESTIGATOR} this shell exports"
      else
        stockout_later="$DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR"
        stockout_restorer="the shipped ENABLE_STOCKOUT_INVESTIGATOR default (${DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR})"
      fi
      if is_truthy "$stockout_chosen"; then
        if is_truthy "$stockout_later"; then
          stockout_chosen=""
        elif ! install_env_records_key "$destination" ENABLE_STOCKOUT_INVESTIGATOR && is_truthy "${SHELL_ENABLE_STOCKOUT_INVESTIGATOR:-false}"; then
          if [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED:-false}" != "true" ]; then
            stockout_source_label="ENABLE_STOCKOUT_INVESTIGATOR"
          fi
          stockout_consequence="A later upgrade.sh run or another shell without ENABLE_STOCKOUT_INVESTIGATOR exported renders the stockout investigator from ${stockout_restorer}, so it deletes the Log Router sink, Pub/Sub topic, subscription, and AgentPlugin this run enabled."
        elif [ -n "${SHELL_ENABLE_STOCKOUT_INVESTIGATOR:-}" ] && ! install_env_records_key "$destination" ENABLE_STOCKOUT_INVESTIGATOR && ! is_truthy "$SHELL_ENABLE_STOCKOUT_INVESTIGATOR"; then
          stockout_consequence="A later run without it renders the stockout investigator from ${stockout_restorer} (and in other shells from the shipped default (${DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR})), so the next upgrade.sh or --menu apply deletes the Log Router sink, Pub/Sub topic, subscription, and AgentPlugin this run enabled."
        else
          stockout_consequence="A later run without it renders the stockout investigator from ${stockout_restorer}, so the next upgrade.sh or --menu apply deletes the Log Router sink, Pub/Sub topic, subscription, and AgentPlugin this run enabled."
        fi
      elif is_truthy "$stockout_later"; then
        if install_env_records_key "$destination" ENABLE_STOCKOUT_INVESTIGATOR; then
          stockout_consequence="A later run without it renders the stockout investigator from ${stockout_restorer}, so the next upgrade.sh or --menu apply re-enables the stockout investigator this run turned off."
        else
          stockout_consequence="A later run without it re-reads ${stockout_restorer}, which re-enables the stockout investigator this run turned off."
        fi
      else
        stockout_chosen=""
      fi
    fi
    if [ -n "$stockout_chosen" ]; then
      STOCKOUT_DRIFT_WARNED_IN_BOOTSTRAP="true"
    fi
    warn_unrecorded_interview_answers "$destination"
    note_unrecorded_network_policy_acceptance "$destination"
    # The flags that override a recorded value for one run. This function
    # never rewrites an existing file (record_gitops_forge_keys and
    # record_github_gitops_keys, once the run commits, are the writers of an
    # existing file, for the GitOps keys only), so only a first install can
    # record any of them on the operator's behalf.
    warn_flag_beats_unrecorded_file_value "$destination" NAMESPACE --agent-namespace \
      "${PARAM_AGENT_NAMESPACE:-}" \
      "A later run without it resolves the default namespace, renders tfvars for that one, looks for the recovered Secret there, and is refused by lifecycle.sh's guard_release_namespace." \
      false \
      "every later install.sh, upgrade.sh and --menu run"
    warn_flag_beats_unrecorded_file_value "$destination" ENABLE_GKE_BACKUP_PLAN --enable-gke-backup-plan \
      "${PARAM_ENABLE_GKE_BACKUP_PLAN:-}" \
      "A later run without it re-reads the recorded value and plans the BackupPlan's destruction; once a backup has been taken the API refuses that destroy and the apply fails partway instead." \
      true \
      "every later install.sh run"
    warn_flag_beats_unrecorded_file_value "$destination" DISALLOW_SECRETS_READ --disallow-secrets-read \
      "${PARAM_DISALLOW_SECRETS_READ:-}" \
      "A later run without it renders the PlatformAgent from what the file records; upgrade.sh and --menu take no --disallow-secrets-read, so the next of either puts the reader ClusterRole's secrets rule back to the recorded or existing state." \
      true \
      "every later install.sh run"
    warn_flag_beats_unrecorded_file_value "$destination" WEB_CONSOLE_ENABLED --enable-web-console \
      "${PARAM_ENABLE_WEB_CONSOLE:-}" \
      "A later run without it renders the web console from what the file records; upgrade.sh and --menu take no --enable-web-console, so the next of either puts the console back to the recorded or default state." \
      true \
      "every later install.sh run"
    warn_flag_beats_unrecorded_file_value "$destination" ENABLE_STOCKOUT_INVESTIGATOR "$stockout_source_label" \
      "$stockout_chosen" \
      "$stockout_consequence" \
      true \
      "every later install.sh run (upgrade.sh takes no such flag, or save the setting with './install.sh --menu')"
    # Five consequence strings, unlike every other call here, which take one.
    # This key is the only one whose consequence varies, and it varies on
    # three things at once.
    #
    # Direction. Turning it ON leaves the loss for a later run; turning it OFF
    # over something that asks for it on does the destroying now, and the later
    # run re-reads that source and puts it back. The wrong one of those tells
    # the operator the destruction is deferred at the moment it is about to
    # happen.
    #
    # Whether anything is destroyed at all, which the TF_VAR_ block below
    # explains.
    #
    # And whether the source a later run restores from is the shipped default
    # rather than the file or the shell, which is the fifth string and the one
    # the flipped default added: it is the only case where nothing ever asked
    # for the trio, so it is the only one that cannot assert the trio is there
    # to destroy.
    #
    # A string that covered every case would say nothing an operator could act
    # on, and each of these is read by someone about to be surprised.
    local drift_detector_chosen="${PARAM_ENABLE_DRIFT_DETECTOR:-}"
    local drift_detector_recorded drift_detector_consequence drift_detector_turning_off=""
    # Both drift keys in one evaluation of the file, in this shell, so the two
    # reads below and the guard's own presence test share it.
    read_recorded_install_env_values "$destination" ENABLE_DRIFT_DETECTOR TF_VAR_enable_drift_pubsub
    drift_detector_recorded="$(recorded_install_env_value "$destination" ENABLE_DRIFT_DETECTOR 2>/dev/null || true)"
    # What a later run that passes no flag resolves the key to, and where it
    # reads it back from. One cascade, because the guard's whole question is
    # whether this run differs from that run, and a value and a source that
    # disagree would name one thing and warn about another.
    #
    # The file when it records one; otherwise this shell's own export --
    # PARAM_ENABLE_DRIFT_DETECTOR is seeded from the environment before
    # parse_args overwrites it, so that export is what the next run from this
    # shell chooses and what an upgrade.sh from it regenerates on.
    # SHELL_ENABLE_DRIFT_DETECTOR rather than ENABLE_DRIFT_DETECTOR because
    # main() has already overwritten the latter with this run's choice; the
    # comment beside the capture has the consequence of reading the wrong one.
    # Otherwise the shipped default, which is the arm that carries the weight
    # now that DEFAULT_ENABLE_DRIFT_DETECTOR is true: saying nothing is on, so
    # the file being silent no longer means a later run leaves the detector
    # alone -- it means a later run turns it on.
    #
    # Emptiness decides each step, not truthiness, which it did not have to
    # before. With the default false an unset export and an exported `false`
    # both resolved to off, so conflating them was harmless; with the default
    # true only the second is off, and reading a set-but-falsy export as
    # "absent" would fall through to the default and claim a later run turns
    # the detector on when that shell turns it off.
    local drift_detector_restorer drift_detector_later drift_detector_later_is_default=""
    if [ -n "$drift_detector_recorded" ]; then
      drift_detector_later="$drift_detector_recorded"
      drift_detector_restorer="$destination"
    elif [ -n "${SHELL_ENABLE_DRIFT_DETECTOR:-}" ]; then
      drift_detector_later="$SHELL_ENABLE_DRIFT_DETECTOR"
      drift_detector_restorer="the ENABLE_DRIFT_DETECTOR=${SHELL_ENABLE_DRIFT_DETECTOR} this shell exports"
    else
      drift_detector_later="$DEFAULT_ENABLE_DRIFT_DETECTOR"
      drift_detector_restorer="the shipped ENABLE_DRIFT_DETECTOR default (${DEFAULT_ENABLE_DRIFT_DETECTOR})"
      drift_detector_later_is_default="true"
    fi
    # Warn only on a disagreement, in either direction. Both arms of this
    # swapped when the default did. `--enable-drift-detector` over a file that
    # records nothing used to be the reversal worth announcing and is now what
    # the install does anyway, so it says nothing; `--enable-drift-detector=false`
    # over that same file used to be the harmless one and is now the reversal,
    # because the flag applies to this run and the next run reads the default
    # and turns the detector back on. Getting this backwards is silent either
    # way: a warning nobody needs, or an opt-out that expires without a word.
    if [ -n "$drift_detector_chosen" ]; then
      if is_truthy "$drift_detector_chosen"; then
        if is_truthy "$drift_detector_later"; then
          drift_detector_chosen=""
        fi
      elif is_truthy "$drift_detector_later"; then
        drift_detector_turning_off="true"
      else
        drift_detector_chosen=""
      fi
    fi
    # The other axis: whether dropping the two tfvars keys destroys the ingress
    # at all. It does not on an install whose install.env carries a hand-written
    # TF_VAR_enable_drift_pubsub=true line, which was the only front-door route
    # to the ingress before this key existed. write_tfvars_from_state omits both
    # drift keys rather than writing false precisely so that line keeps working,
    # and a tfvars key beats TF_VAR_, so dropping them there stops the detector
    # and leaves the sink, topic and subscription standing. Telling that
    # operator their audit records are about to be deleted is how a warning gets
    # discounted, and this is the population most likely to try the new key.
    #
    # Which source answers that depends on which apply the sentence is about,
    # and the two branches below are about different ones.
    #
    # Turning off asks about the apply that is seconds away. Terraform reads
    # TF_VAR_ out of the environment the front door hands it, and nothing on
    # the way here unsets TF_VAR_* (load_install_env clears NAMESPACE and the
    # five SCOPE_ keys, upgrade.sh clears three more, neither list reaches
    # these), so a hand-written file line and a shell export both survive to
    # `terraform apply` and either one keeps the trio standing through it.
    # Reading only the file would tell the exporting operator this apply
    # deletes their audit records when it does not, which is how a warning
    # gets discounted.
    #
    # Turning on asks about a later run, and a later run is from whatever
    # shell the operator is in by then, so only the file line counts. An
    # operator who provisioned the ingress with
    # `TF_VAR_enable_drift_pubsub=true ./install.sh` and recorded nothing has
    # an upgrade.sh from a clean shell that regenerates tfvars with neither
    # key, falls to the variable's false default and destroys the trio;
    # promising them a sink that survives is the same discounting in the
    # other direction. This function never rewrites an existing file, so a
    # line read here is a line that is still there after.
    #
    # There is no caveat on the turning-off branch any more, and the default
    # is why. It used to read "the first run from a shell exporting neither
    # destroys them", which was true while a clean-shell run that found the
    # file silent wrote neither tfvars key. Such a run now falls to
    # DEFAULT_ENABLE_DRIFT_DETECTOR, writes both and provisions the trio, so
    # on every path that could still reach the caveat the sentence is false --
    # and it was spliced in front of a clause saying a later run starts the
    # detector again, which it would now flatly contradict.
    local drift_ingress_recorded
    drift_ingress_recorded="$(recorded_install_env_value "$destination" TF_VAR_enable_drift_pubsub 2>/dev/null || true)"
    local drift_ingress_keeper_file="" drift_ingress_keeper_now=""
    if is_truthy "${drift_ingress_recorded:-false}"; then
      drift_ingress_keeper_file="the TF_VAR_enable_drift_pubsub line in ${destination}"
      drift_ingress_keeper_now="$drift_ingress_keeper_file"
    elif is_truthy "${TF_VAR_enable_drift_pubsub:-false}"; then
      drift_ingress_keeper_now="TF_VAR_enable_drift_pubsub in this shell's environment"
    fi
    if [ -n "$drift_detector_turning_off" ]; then
      if [ -n "$drift_ingress_keeper_now" ]; then
        drift_detector_consequence="This run writes neither drift tfvars key, so it stops the detector now; ${drift_ingress_keeper_now} keeps the Log Router sink, the drift-audit topic and its subscription, which go on retaining records nothing reads. A later run without the flag re-reads ${drift_detector_restorer} and starts the detector again."
      elif [ -n "$drift_detector_later_is_default" ]; then
        # The default arm hedges the destroy where the other two assert it,
        # and the file being silent is the reason. A recorded or exported
        # value means some earlier run was told to provision the trio; the
        # default means nothing was ever told anything, so the trio exists
        # only if a run since this release already applied it -- which, for
        # the first run after an upgrade, it has not. Asserting a destroy
        # there would promise the operator the loss of audit records they do
        # not have, and a warning that over-claims once is discounted after.
        drift_detector_consequence="This run writes neither drift tfvars key, so the detector is off for it, and this apply destroys the Log Router sink, the drift-audit topic and its subscription along with the audit records retained there if a run since the detector became the default provisioned them -- with -auto-approve and no plan shown first. A later run without the flag re-reads ${drift_detector_restorer} and provisions them again, empty."
      else
        drift_detector_consequence="This run writes neither drift tfvars key, so this apply destroys the Log Router sink, the drift-audit topic and its subscription along with the audit records retained there, with -auto-approve and no plan shown first; a later run without the flag re-reads ${drift_detector_restorer} and provisions them again, empty."
      fi
    elif [ -n "$drift_ingress_keeper_file" ]; then
      drift_detector_consequence="This key writes both drift tfvars keys, so a later run without it re-reads ${drift_detector_restorer}, writes neither and stops the detector; ${drift_ingress_keeper_file} keeps the Log Router sink, the drift-audit topic and its subscription, which go on retaining records nothing reads."
    else
      drift_detector_consequence="This key writes both drift tfvars keys, so a later run without it re-reads ${drift_detector_restorer}, writes neither, and the apply destroys the Log Router sink, the drift-audit topic and its subscription along with the audit records retained there; the front door applies with -auto-approve, so nobody is shown that plan first."
    fi
    # The trailing true is empty_is_unrecorded, and it is what keeps this call
    # agreeing with the cascade above: that reads the recorded value with -n,
    # so a bare ENABLE_DRIFT_DETECTOR= line falls through to the default arm
    # and is already being warned about as a reversal. Without it the helper
    # would read the same "" as a recorded `false`, agree with the flag and
    # print nothing.
    warn_flag_beats_unrecorded_file_value "$destination" ENABLE_DRIFT_DETECTOR --enable-drift-detector \
      "$drift_detector_chosen" \
      "$drift_detector_consequence" \
      true \
      "every later install.sh run -- and upgrade.sh takes no such flag, regenerating tfvars from the file and from whatever the calling shell still exports, so the file is the only remedy that does not depend on which shell runs the upgrade" \
      true
    # Gateway redaction: a flag sets it for this run, and the next upgrade.sh
    # or --menu apply regenerates from the file. On by default (#8467), so an
    # empty recorded value reads as on, as the generator reads it. =true over
    # an unrecorded or empty value is undone only in the IP action: an
    # explicit true pseudonymises IP literals when no action is set, and the
    # default leaves them alone, so it warns only when no action is set.
    local redaction_flag_warn=""
    if [ -n "${PARAM_LITELLM_REDACTION_ENABLED:-}" ] && ! is_truthy "$PARAM_LITELLM_REDACTION_ENABLED"; then
      redaction_flag_warn="$PARAM_LITELLM_REDACTION_ENABLED"
    elif [ -n "${PARAM_LITELLM_REDACTION_ENABLED:-}" ] && install_env_records_key "$destination" LITELLM_REDACTION_ENABLED \
      && [ -n "$(recorded_install_env_value "$destination" LITELLM_REDACTION_ENABLED)" ]; then
      redaction_flag_warn="$PARAM_LITELLM_REDACTION_ENABLED"
    elif [ -n "${PARAM_LITELLM_REDACTION_ENABLED:-}" ] && [ -z "${PARAM_LITELLM_REDACTION_IP_ACTION:-}" ] \
      && [ -z "$(recorded_install_env_value "$destination" LITELLM_REDACTION_IP_ACTION)" ]; then
      redaction_flag_warn="$PARAM_LITELLM_REDACTION_ENABLED"
    fi
    warn_flag_beats_unrecorded_file_value "$destination" LITELLM_REDACTION_ENABLED --litellm-redaction \
      "$redaction_flag_warn" \
      "A later run without it renders gateway redaction from what the file records, on when it records none but then leaving IP literals alone unless the file sets LITELLM_REDACTION_IP_ACTION, so the next upgrade.sh or --menu apply can undo what this run set." \
      true \
      "every later install.sh run" \
      true
    warn_flag_beats_unrecorded_file_value "$destination" LITELLM_REDACTION_IP_ACTION --litellm-redaction-ip-action \
      "${PARAM_LITELLM_REDACTION_IP_ACTION:-}" \
      "A later run without it takes the IP action the file records; when it records none, IP literals are left alone, or pseudonymised if the file records LITELLM_REDACTION_ENABLED=true." \
      false \
      "every later install.sh run"
    warn_flag_beats_unrecorded_file_value "$destination" LITELLM_REDACTION_IP_ALLOW_CIDRS --litellm-redaction-ip-allow-cidrs \
      "${PARAM_LITELLM_REDACTION_IP_ALLOW_CIDRS:-}" \
      "A later run without it takes the networks the file records, and the model stops seeing the addresses only this run allowed." \
      false \
      "every later install.sh run"
    # The scoped service account pool: a flag arms or disarms it, or moves its
    # cap, for this run, and the next upgrade.sh or --menu apply regenerates
    # from the file and reverses it either way, so the consequence is read in
    # both directions rather than assuming the flag armed.
    warn_flag_beats_unrecorded_file_value "$destination" SCOPED_SA_POOL_ENABLED --scoped-sa-pool-enabled \
      "${PARAM_SCOPED_SA_POOL_ENABLED:-}" \
      "A later run without it renders the pool from what the file records, so the next upgrade.sh or --menu apply reverses this run's choice: pool accounts this run created are deleted and the broker disarmed, or accounts this run deleted are recreated and the broker re-armed." \
      true \
      "every later install.sh run"
    warn_flag_beats_unrecorded_file_value "$destination" SCOPED_SA_POOL_MAX_ACCOUNTS --scoped-sa-pool-max-accounts \
      "${PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS:-}" \
      "A later run without it takes the cap the file records, or the module's 100 when it records none, and refuses a pool past that at plan." \
      false \
      "every later install.sh run"
    # The scope keys: a flag applies its declaration for this run, and the
    # next full upgrade regenerates from the file, so a project the file does
    # not name is dropped again, its bindings revoked and its profiles retired.
    local scope_key scope_flag scope_value
    for scope_key in SCOPE_PROJECTS SCOPE_FOLDERS SCOPE_ORGANIZATIONS SCOPE_SHARED_VPC_HOSTS SCOPE_METRICS_SCOPES SCOPE_MAX_PROJECTS SCOPE_EXCLUDE_PROJECTS SCOPE_EXCLUDE_CLUSTERS; do
      case "$scope_key" in
        SCOPE_PROJECTS) scope_flag="--scope-projects"; scope_value="${PARAM_SCOPE_PROJECTS:-}" ;;
        SCOPE_FOLDERS) scope_flag="--scope-folders"; scope_value="${PARAM_SCOPE_FOLDERS:-}" ;;
        SCOPE_ORGANIZATIONS) scope_flag="--scope-organizations"; scope_value="${PARAM_SCOPE_ORGANIZATIONS:-}" ;;
        SCOPE_SHARED_VPC_HOSTS) scope_flag="--scope-shared-vpc-hosts"; scope_value="${PARAM_SCOPE_SHARED_VPC_HOSTS:-}" ;;
        SCOPE_METRICS_SCOPES) scope_flag="--scope-metrics-scopes"; scope_value="${PARAM_SCOPE_METRICS_SCOPES:-}" ;;
        SCOPE_MAX_PROJECTS) scope_flag="--scope-max-projects"; scope_value="${PARAM_SCOPE_MAX_PROJECTS:-}" ;;
        SCOPE_EXCLUDE_PROJECTS) scope_flag="--scope-exclude-projects"; scope_value="${PARAM_SCOPE_EXCLUDE_PROJECTS:-}" ;;
        *) scope_flag="--scope-exclude-clusters"; scope_value="${PARAM_SCOPE_EXCLUDE_CLUSTERS:-}" ;;
      esac
      warn_flag_beats_unrecorded_file_value "$destination" "$scope_key" "$scope_flag" \
        "$scope_value" \
        "A later run without it regenerates the scope from the file: a project, folder, organisation, Shared VPC host or Metrics Scope the file does not name is dropped from the scope on the next full upgrade, its read roles revoked and its Cluster Agent profiles retired over the reconcile's next two clean runs." \
        false \
        "every later install.sh run"
    done
    return 0
  fi
  if [ "$PARAM_DRY_RUN" = "true" ]; then
    print_info "Dry-run: not creating ${destination}."
    return 0
  fi

  local old_umask
  old_umask="$(umask)"
  umask 077
  local tmp="${destination}.tmp"
  {
    printf '%s\n' "# kube-agents install configuration, created by install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)."
    printf '%s\n' "# This file is yours now: install.sh reads it and writes to it only as scripts/installer/README.md (\"install.env\") lists."
    printf '%s\n' "# Edit it and re-run the installer to change the install."
    printf '%s\n' "# See install.env.example for every supported key and what it does."
    printf '%s\n' "#"
    printf '%s\n' "# Installed at image tag ${image_tag}. IMAGE_TAG is deliberately absent:"
    printf '%s\n' "# it is chosen per run with --image-tag, not inherited."
    printf '\n'
  } > "$tmp"
  write_env_var "$tmp" PROJECT_ID "${PROJECT_ID:-}"
  write_env_var "$tmp" CLUSTER_NAME "${CLUSTER_NAME:-}"
  write_env_var "$tmp" REGION "${REGION:-}"
  write_env_var "$tmp" CLUSTER_MODE "${CLUSTER_MODE:-}"
  # Only when set: a first install that inherits a size records it, because
  # every later run reads the file alone, and a size missing there would read
  # as the lower default. Unset, later runs follow the default.
  if [ -n "${PLATFORM_AGENT_STORAGE_SIZE:-}" ]; then
    write_env_var "$tmp" PLATFORM_AGENT_STORAGE_SIZE "$PLATFORM_AGENT_STORAGE_SIZE"
  fi
  if [ -n "${PLATFORM_AGENT_SIZING_PROFILE:-}" ]; then
    write_env_var "$tmp" PLATFORM_AGENT_SIZING_PROFILE "$PLATFORM_AGENT_SIZING_PROFILE"
  fi
  if [ -n "${TF_VAR_sizing_profile:-}" ]; then
    write_env_var "$tmp" TF_VAR_sizing_profile "$TF_VAR_sizing_profile"
  fi
  write_env_var "$tmp" MODEL_PROVIDER "${MODEL_PROVIDER:-}"
  write_env_var "$tmp" MODEL_DEFAULT_NAME "${MODEL_DEFAULT_NAME:-}"
  write_env_var "$tmp" MODEL_MAX_TOKENS "${MODEL_MAX_TOKENS:-}"
  write_env_var "$tmp" LITELLM_REDACTION_ENABLED "${LITELLM_REDACTION_ENABLED:-$DEFAULT_LITELLM_REDACTION_ENABLED}"
  write_env_var "$tmp" LITELLM_REDACTION_IP_ACTION "${LITELLM_REDACTION_IP_ACTION:-$DEFAULT_LITELLM_REDACTION_IP_ACTION}"
  write_env_var "$tmp" LITELLM_REDACTION_IP_ALLOW_CIDRS "${LITELLM_REDACTION_IP_ALLOW_CIDRS:-}"
  write_env_var "$tmp" LITELLM_REDACTION_RULES "${LITELLM_REDACTION_RULES:-}"
  # The gateway's spend ceiling, install.env only (no flag): recorded so every
  # later run, which reads the file alone, keeps it. Empty takes the defaults
  # (0, no ceiling; 1d) in the tfvars generator.
  write_env_var "$tmp" LITELLM_BUDGET_USD "${LITELLM_BUDGET_USD:-}"
  write_env_var "$tmp" LITELLM_BUDGET_PERIOD "${LITELLM_BUDGET_PERIOD:-}"
  write_env_var "$tmp" VERTEX_PROJECT_ID "${VERTEX_PROJECT_ID:-}"
  write_env_var "$tmp" VERTEX_LOCATION "${VERTEX_LOCATION:-}"
  write_env_var "$tmp" VERTEX_MANAGE_SERVING_PROJECT "${VERTEX_MANAGE_SERVING_PROJECT:-}"
  # The daily alert ceilings, recorded even when empty. An empty key keeps the
  # image default, and the line shows where to set the ceiling. A value that
  # was exported only for this run then also applies on the next upgrade.sh.
  local alert_key
  for alert_key in $ALERT_DAILY_LIMIT_KEYS; do
    write_env_var "$tmp" "$alert_key" "${!alert_key:-}"
  done
  write_secret_env_var "$tmp" GEMINI_API_KEY "${GEMINI_API_KEY:-}"
  write_secret_env_var "$tmp" OPENAI_API_KEY "${OPENAI_API_KEY:-}"
  write_secret_env_var "$tmp" ANTHROPIC_API_KEY "${ANTHROPIC_API_KEY:-}"
  # Only for this provider, so every other install's file stays as it was.
  if [ "${MODEL_PROVIDER:-}" = "openai_compatible" ]; then
    write_env_var "$tmp" OPENAI_COMPATIBLE_API_BASE "${OPENAI_COMPATIBLE_API_BASE:-}"
    write_env_var "$tmp" OPENAI_COMPATIBLE_TARGET_PORT "${OPENAI_COMPATIBLE_TARGET_PORT:-}"
    write_env_var "$tmp" OPENAI_COMPATIBLE_EGRESS_CIDRS "${OPENAI_COMPATIBLE_EGRESS_CIDRS:-}"
    write_env_var "$tmp" OPENAI_COMPATIBLE_CA_SECRET_NAME "${OPENAI_COMPATIBLE_CA_SECRET_NAME:-}"
    write_secret_env_var "$tmp" OPENAI_COMPATIBLE_API_KEY "${OPENAI_COMPATIBLE_API_KEY:-}"
  fi
  write_env_var "$tmp" LITELLM_ENV_SECRET_NAME "${LITELLM_ENV_SECRET_NAME:-}"
  write_env_var "$tmp" ALLOWED_USERS "${ALLOWED_USERS:-}"
  write_env_var "$tmp" CHAT_PROJECT_ID "${CHAT_PROJECT_ID:-}"
  write_env_var "$tmp" CHAT_MANAGE_PROJECT "${CHAT_MANAGE_PROJECT:-}"
  write_env_var "$tmp" CHAT_TOPIC_NAME "${CHAT_TOPIC_NAME:-}"
  write_env_var "$tmp" CHAT_SUB_NAME "${CHAT_SUB_NAME:-}"
  write_env_var "$tmp" GOOGLE_CHAT_ENABLED "${GOOGLE_CHAT_ENABLED:-$DEFAULT_GOOGLE_CHAT_ENABLED}"
  write_env_var "$tmp" GOOGLE_CHAT_HOME_CHANNEL "${GOOGLE_CHAT_HOME_CHANNEL:-}"
  write_env_var "$tmp" GOOGLE_CHAT_HOME_CHANNEL_POLICY "${GOOGLE_CHAT_HOME_CHANNEL_POLICY:-}"
  write_env_var "$tmp" GOOGLE_CHAT_MODE "${GOOGLE_CHAT_MODE:-$DEFAULT_GOOGLE_CHAT_MODE}"
  write_env_var "$tmp" SLACK_ENABLED "${SLACK_ENABLED:-$DEFAULT_SLACK_ENABLED}"
  write_secret_env_var "$tmp" SLACK_BOT_TOKEN "${SLACK_BOT_TOKEN:-}"
  write_secret_env_var "$tmp" SLACK_APP_TOKEN "${SLACK_APP_TOKEN:-}"
  write_env_var "$tmp" SLACK_ALLOWED_USERS "${SLACK_ALLOWED_USERS:-}"
  write_env_var "$tmp" SLACK_HOME_CHANNEL "${SLACK_HOME_CHANNEL:-}"
  write_env_var "$tmp" SLACK_HOME_CHANNEL_NAME "${SLACK_HOME_CHANNEL_NAME:-}"
  write_env_var "$tmp" SLACK_HOME_CHANNEL_POLICY "${SLACK_HOME_CHANNEL_POLICY:-}"
  write_secret_env_var "$tmp" API_SERVER_KEY "${API_SERVER_KEY:-}"
  write_env_var "$tmp" PLATFORM_AGENT_PERMISSION_SET "${PLATFORM_AGENT_PERMISSION_SET:-$DEFAULT_PERMISSION_SET}"
  if [ "${PLATFORM_AGENT_PERMISSION_SET:-}" = "custom" ]; then
    write_env_var "$tmp" PLATFORM_AGENT_CUSTOM_ROLES "${PLATFORM_AGENT_CUSTOM_ROLES:-}"
  fi
  # No flag and no interview question, like GVISOR_POOL_NAME: install.env is
  # the one place that sets it, and the generator applies the default when
  # nothing does. Recorded so the file carries the key an upgrade reads.
  write_env_var "$tmp" ENABLE_CALENDAR_MODE_ADVICE "${ENABLE_CALENDAR_MODE_ADVICE:-$DEFAULT_ENABLE_CALENDAR_MODE_ADVICE}"
  # Recorded even when empty: the generator renders the scope block from these
  # on every run, and a later upgrade.sh that finds no line renders the same
  # empty block, so the presence of the keys is what tells an operator where
  # a project is declared.
  write_env_var "$tmp" SCOPE_PROJECTS "${SCOPE_PROJECTS:-}"
  write_env_var "$tmp" SCOPE_FOLDERS "${SCOPE_FOLDERS:-}"
  write_env_var "$tmp" SCOPE_ORGANIZATIONS "${SCOPE_ORGANIZATIONS:-}"
  write_env_var "$tmp" SCOPE_SHARED_VPC_HOSTS "${SCOPE_SHARED_VPC_HOSTS:-}"
  write_env_var "$tmp" SCOPE_METRICS_SCOPES "${SCOPE_METRICS_SCOPES:-}"
  write_env_var "$tmp" SCOPE_MAX_PROJECTS "${SCOPE_MAX_PROJECTS:-}"
  write_env_var "$tmp" SCOPE_EXCLUDE_PROJECTS "${SCOPE_EXCLUDE_PROJECTS:-}"
  write_env_var "$tmp" SCOPE_EXCLUDE_CLUSTERS "${SCOPE_EXCLUDE_CLUSTERS:-}"
  write_env_var "$tmp" SCOPED_SA_POOL_ENABLED "${SCOPED_SA_POOL_ENABLED:-$SCOPED_SA_POOL_ENABLED_DEFAULT}"
  write_env_var "$tmp" SCOPED_SA_POOL_MAX_ACCOUNTS "${SCOPED_SA_POOL_MAX_ACCOUNTS:-}"
  write_env_var "$tmp" GITOPS_ORG "${GITOPS_ORG:-}"
  write_env_var "$tmp" GITOPS_REPO "${GITOPS_REPO:-}"
  write_env_var "$tmp" GITHUB_APP_ID "${GITHUB_APP_ID:-}"
  # The forge, host and Secret NAME only. The token, and the path of the file
  # it came from, are never recorded: a re-run asks again or keeps the Secret.
  if gitops_forge_uses_token "${GITOPS_FORGE:-github}"; then
    write_env_var "$tmp" GITOPS_FORGE "${GITOPS_FORGE}"
    write_env_var "$tmp" GITOPS_HOST "${GITOPS_HOST:-}"
    write_env_var "$tmp" GITLAB_TOKEN_SECRET "${GITLAB_TOKEN_SECRET:-}"
    write_env_var "$tmp" GITOPS_CA_SECRET "${GITOPS_CA_SECRET:-}"
    if [ -n "${GITOPS_IDENTITY:-}" ]; then
      write_env_var "$tmp" GITOPS_IDENTITY "${GITOPS_IDENTITY}"
    fi
  elif [ -n "${GITOPS_HOST:-}" ]; then
    # A GitHub Enterprise Server: the forge, its host and the CA Secret's
    # name. A github.com install records none of them, as before.
    write_env_var "$tmp" GITOPS_FORGE "github"
    write_env_var "$tmp" GITOPS_HOST "${GITOPS_HOST}"
    write_env_var "$tmp" GITOPS_CA_SECRET "${GITOPS_CA_SECRET:-}"
  fi
  write_env_var "$tmp" KMS_KEYRING "${KMS_KEYRING:-}"
  write_env_var "$tmp" KMS_KEY "${KMS_KEY:-}"
  # A minter key this install shares on purpose (#3504), kept beside its names.
  if [ -n "${MINTER_SHARED_KEY:-}" ]; then
    write_env_var "$tmp" MINTER_SHARED_KEY "${MINTER_SHARED_KEY}"
  fi
  write_env_var "$tmp" MEMORY "$PARAM_MEMORY"
  write_env_var "$tmp" USER_PROFILE_ENABLED "${USER_PROFILE_ENABLED:-$DEFAULT_USER_PROFILE_ENABLED}"
  write_env_var "$tmp" HERMES_DASHBOARD_ENABLED "${HERMES_DASHBOARD_ENABLED:-$DEFAULT_ENABLE_WEBUI}"
  write_env_var "$tmp" WEB_CONSOLE_ENABLED "${WEB_CONSOLE_ENABLED:-$DEFAULT_ENABLE_WEB_CONSOLE}"
  write_env_var "$tmp" ENABLE_GVISOR "${ENABLE_GVISOR:-$DEFAULT_ENABLE_GVISOR}"
  write_env_var "$tmp" ENABLE_GKE_BACKUP_PLAN "${ENABLE_GKE_BACKUP_PLAN:-$DEFAULT_ENABLE_GKE_BACKUP_PLAN}"
  if [ -n "${DISALLOW_SECRETS_READ:-}" ]; then
    write_env_var "$tmp" DISALLOW_SECRETS_READ "${DISALLOW_SECRETS_READ}"
  fi
  write_env_var "$tmp" ENABLE_PUBSUB_PLATFORM "${PARAM_ENABLE_PUBSUB_PLATFORM:-$DEFAULT_ENABLE_PUBSUB_PLATFORM}"
  write_env_var "$tmp" ENABLE_STOCKOUT_INVESTIGATOR "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR:-$DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR}"
  write_env_var "$tmp" ENABLE_DRIFT_DETECTOR "${PARAM_ENABLE_DRIFT_DETECTOR:-$DEFAULT_ENABLE_DRIFT_DETECTOR}"
  # Recorded only when this run accepted it -- the decision, not the flag: a
  # flag passed against a cluster that already enforces accepted nothing. The
  # key is a standing decision about this cluster, and every later generator
  # run -- upgrade.sh, the Day-2 menu -- must carry it, or it emits
  # accept_no_network_policy = false and the module refuses the plan this
  # install already passed.
  if [ "${NETWORK_POLICY_ENFORCEMENT:-}" = "$NP_ENFORCEMENT_ABSENT_ACCEPTED" ]; then
    write_env_var "$tmp" ACCEPT_NO_NETWORK_POLICY "true"
  fi

  write_env_var "$tmp" REGISTRY_PREFIX "${REGISTRY_PREFIX:-}"
  if [ -n "${THIRD_PARTY_REGISTRY_PREFIX:-}" ]; then
    write_env_var "$tmp" THIRD_PARTY_REGISTRY_PREFIX "${THIRD_PARTY_REGISTRY_PREFIX}"
  fi
  # Recorded only when this run set one. Almost every install takes the
  # defaults, and a default copied here would freeze at this release; the
  # install that did set one (a second install in the project) must keep it,
  # because losing the line renames -- that is, replaces -- the account.
  # NAMESPACE is not in that list, and is handled separately below: the
  # ambient variable must not be frozen, but a flag must be.
  local identity_key
  for identity_key in PLATFORM_AGENT_GSA_NAME GITHUB_MINTER_GSA_NAME GITHUB_MINTER_KSA_NAME LITELLM_GSA_NAME CHAT_GSA_NAME GKE_DB_KMS_KEYRING GKE_DB_KMS_KEY; do
    if [ -n "${!identity_key:-}" ]; then
      write_env_var "$tmp" "$identity_key" "${!identity_key}"
    fi
  done
  # NAMESPACE, and only when --agent-namespace put it there.
  #
  # NAMESPACE itself in the ambient environment is not consulted:
  # bootstrap_install_env clears it so a stray shell value does not move
  # the release on the next apply. PARAM_AGENT_NAMESPACE carries only the two
  # deliberate routes -- this file's own key, and the flag.
  #
  # Recorded rather than left to the operator, because the flag is the only one
  # of those routes that leaves no trace of itself. A second install that
  # passed it once and omits it next time resolves ${NAMESPACE:-$DEFAULT_NAMESPACE}
  # back to the default: write_tfvars_from_state then renders the wrong
  # namespace, the Secret-recovery loop looks for the tokens somewhere they are
  # not, and lifecycle.sh's guard_release_namespace refuses the install.
  if [ -n "${PARAM_AGENT_NAMESPACE:-}" ]; then
    write_env_var "$tmp" NAMESPACE "$PARAM_AGENT_NAMESPACE"
  fi
  if ! is_truthy "${PERSIST_SECRETS_ON_DISK:-$DEFAULT_PERSIST_SECRETS_ON_DISK}"; then
    printf '\n%s\n' "# PERSIST_SECRETS_ON_DISK=false: credentials are deliberately absent." >> "$tmp"
    write_env_var "$tmp" PERSIST_SECRETS_ON_DISK "false"
  fi
  chmod 600 "$tmp"
  mv -f -- "$tmp" "$destination"
  umask "$old_umask"
  print_success "Wrote your install configuration to: ${destination}"
  print_info "Edit that file and re-run install.sh to change this install. It is never overwritten."
}

matches_release_bundle_ref() {
  local repo_dir="$1"
  local expected_ref="$2"
  local bundle_file="${repo_dir}/${KUBE_AGENTS_RELEASE_BUNDLE_MARKER}"

  if [ -f "$bundle_file" ]; then
    local bundle_version bundle_tag
    bundle_version="$(grep -E "$RELEASE_BUNDLE_VERSION_KEY_RE" "$bundle_file" 2>/dev/null | cut -d'=' -f2- | tr -d '[:space:]' || echo "")"
    bundle_tag="$(grep -E "$RELEASE_BUNDLE_TAG_KEY_RE" "$bundle_file" 2>/dev/null | cut -d'=' -f2- | tr -d '[:space:]' || echo "")"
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

verify_local_source_ref() {
  local repo_dir="$1"
  local expected_ref="$2"
  # The installer runs scripts/installer/* from this checkout while deploying
  # the container image built from $expected_ref, so a mismatch means the cluster
  # gets manifests from one revision and an agent runtime from another. --dry-run
  # touches nothing, and --allow-unverified-source is the explicit opt-out for
  # developing against locally modified scripts; both downgrade this to a warning.
  local lenient="false"
  local unverified="false"
  if [ "$PARAM_DRY_RUN" = "true" ] || [ "$PARAM_ALLOW_UNVERIFIED_SOURCE" = "true" ]; then
    lenient="true"
  fi
  if [ "$SOURCE_REF_VERIFIED" = "${repo_dir}@${expected_ref}" ]; then
    return 0
  fi

  if ! git -C "$repo_dir" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    # In official stamped release archives (unpacked tarball/zip outside Git),
    # BAKED_RELEASE_VERSION is stamped during release automation.
    if [ -n "${BAKED_RELEASE_VERSION:-}" ] && [ "${BAKED_RELEASE_VERSION}" = "${expected_ref}" ]; then
      local bundle_version=""
      if bundle_version="$(matches_release_bundle_ref "$repo_dir" "$expected_ref")"; then
        SOURCE_REF_VERIFIED="${repo_dir}@${expected_ref}"
        print_success "Verified install sources match official release bundle ${bundle_version}."
        return 0
      fi
      # BAKED_RELEASE_VERSION belongs to the script that is RUNNING, not to the
      # directory it was handed: a piped release one-liner carries its own
      # version wherever it is run. So when the directory says which release it
      # is and disagrees, that is the answer -- without this, standing in an
      # unpacked older bundle and piping a newer install.sh applied the old
      # tree's Terraform and charts at the new tag and called it verified.
      local tree_release=""
      tree_release="$(release_version_of_source_tree "$repo_dir")"
      if [ -n "$tree_release" ] && [ "$tree_release" != "$expected_ref" ]; then
        if [ "$lenient" = "true" ]; then
          print_warning "Source/image version mismatch: '${repo_dir}' is release '${tree_release}', not '${expected_ref}'."
          SOURCE_REF_VERIFIED="${repo_dir}@${expected_ref}"
          return 0
        fi
        print_error "Refusing to provision from '${repo_dir}': it is release '${tree_release}', not '${expected_ref}'."
        print_info "Pass --allow-unverified-source to provision anyway."
        return 1
      fi
      SOURCE_REF_VERIFIED="${repo_dir}@${expected_ref}"
      print_success "Verified install sources match baked official release ${BAKED_RELEASE_VERSION}."
      return 0
    fi
    if [ "$lenient" = "true" ]; then
      print_warning "Cannot verify source/image alignment because '$repo_dir' is not a Git worktree."
      SOURCE_REF_VERIFIED="${repo_dir}@${expected_ref}"
      return 0
    fi
    print_error "Refusing to provision from an unversioned source directory: $repo_dir"
    print_info "Pass --allow-unverified-source to provision anyway."
    return 1
  fi

  local expected_commit current_commit
  if ! expected_commit="$(git -C "$repo_dir" rev-parse --verify "${expected_ref}^{commit}" 2>/dev/null)"; then
    if [ "$lenient" = "true" ]; then
      print_warning "Cannot verify source/image alignment: ref '$expected_ref' is not present in this checkout."
      SOURCE_REF_VERIFIED="${repo_dir}@${expected_ref}"
      return 0
    fi
    print_error "The requested image/source ref '$expected_ref' is not present in the current checkout. Check out that exact revision first."
    # Only when the tree's own scripts carry the version (the line
    # checkout_is_past_baked_release draws): a piped release install.sh
    # standing in some other checkout that lacks the tag is not a line checkout
    # to be told to fetch.
    if [ -n "${BAKED_RELEASE_VERSION:-}" ] && [ "${BAKED_RELEASE_VERSION}" = "${expected_ref}" ] &&
      [ "$(release_version_of_source_tree "$repo_dir")" = "${BAKED_RELEASE_VERSION}" ]; then
      release_line_recognition_hint "$repo_dir"
    fi
    print_info "Pass --allow-unverified-source to provision anyway."
    return 1
  fi
  current_commit="$(git -C "$repo_dir" rev-parse HEAD)"
  if [ "$current_commit" != "$expected_commit" ]; then
    if [ "$lenient" = "true" ]; then
      unverified="true"
      print_warning "Source/image version mismatch: checkout is ${current_commit}, requested ref resolves to ${expected_commit}."
    else
      print_error "Source/image version mismatch: checkout is ${current_commit}, requested ref resolves to ${expected_commit}."
      # The tag is here and HEAD is not it: a line checkout asked for the release
      # by name (--image-tag with the baked version), one the predicate could not
      # walk (a shallow clone), or an unrelated commit. Same gate as above.
      if [ -n "${BAKED_RELEASE_VERSION:-}" ] && [ "${BAKED_RELEASE_VERSION}" = "${expected_ref}" ] &&
        [ "$(release_version_of_source_tree "$repo_dir")" = "${BAKED_RELEASE_VERSION}" ]; then
        release_line_recognition_hint "$repo_dir"
      fi
      print_info "Pass --allow-unverified-source to provision anyway."
      return 1
    fi
  fi

  if [ -n "$(git -C "$repo_dir" status --porcelain --untracked-files=no)" ]; then
    if [ "$lenient" = "true" ]; then
      unverified="true"
      print_warning "Provisioning scripts have uncommitted changes; they do not match '$expected_ref'."
    else
      print_error "Refusing to provision from a dirty checkout because its sources do not exactly match '$expected_ref'."
      print_info "Pass --allow-unverified-source to provision anyway, or stash the changes first."
      return 1
    fi
  fi

  SOURCE_REF_VERIFIED="${repo_dir}@${expected_ref}"
  if [ "$unverified" = "true" ]; then
    if [ "$PARAM_DRY_RUN" = "true" ]; then
      if [ "$PARAM_ALLOW_UNVERIFIED_SOURCE" = "true" ]; then
        print_warning "Continuing dry run with unverified install sources: preview is continuing (--allow-unverified-source active)."
      else
        print_warning "Continuing dry run with unverified install sources: a real installation would refuse this checkout, but preview is continuing."
      fi
    else
      print_warning "Continuing with unverified install sources: the cluster will get this checkout's configuration plus the image built from ${expected_ref}."
    fi
    return 0
  fi
  print_success "Verified install sources and image ref resolve to commit ${expected_commit}."
}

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

# Move a clone left by an earlier install (or a plain `git clone`) to the
# requested ref. Only the curl | bash path calls this: the two arms that run
# install.sh from a checkout never move it. A clean kube-agents worktree whose
# HEAD is not already the ref is detached at it, a branch it was on (main, say)
# being left behind; the ref is fetched first only when the clone does not have
# it. Every other case prints which one applied and returns 0 so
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

# Put the install sources on disk and return the directory holding them.
# Runs before the interview so a bad source ref or a dirty tree fails immediately,
# and so installer_common.sh — which owns every installer default — can be sourced.
acquire_source_repo() {
  # Stores the directory in the variable named by $1 rather than echoing it: the
  # progress lines below would otherwise be captured along with the path.
  local dest_var="$1"
  local expected_ref="$2"
  local resolved_dir=""
  local script_dir=""
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || echo "")"
  if [ -n "$script_dir" ] && [ -f "${script_dir}/scripts/installer/installer_common.sh" ]; then
    resolved_dir="$script_dir"
    print_success "Using repository directory: $resolved_dir"
  elif [ -f "scripts/installer/installer_common.sh" ]; then
    resolved_dir="$(pwd)"
    print_success "Using current repository directory: $resolved_dir"
  else
    resolved_dir="$(kube_agents_clone_dir)"
    if [ -d "$resolved_dir" ]; then
      refresh_existing_clone "$resolved_dir" "$expected_ref"
    else
      print_info "Cloning kube-agents install sources at '$expected_ref' into $resolved_dir..."
      git clone --filter=blob:none --no-checkout "$KUBE_AGENTS_REPO_URL" "$resolved_dir"
      fetch_source_ref "$resolved_dir" "$expected_ref" "$KUBE_AGENTS_FETCH_DEPTH_OPT"
      git -C "$resolved_dir" checkout --detach FETCH_HEAD
    fi
    cd "$resolved_dir"
  fi
  verify_local_source_ref "$resolved_dir" "$expected_ref"
  printf -v "$dest_var" '%s' "$resolved_dir"
}

# scripts/installer/installer_common.sh is the source of truth for install
# defaults, validation rules, and the terraform.tfvars generator. The installer
# sources it rather than keeping its own copies, which is how the two drifted
# apart before (an installer menu whose permission-set default disagreed with
# the provisioner's, a us-central1 default against us-east4, a second copy of
# derive_kms_location).
source_provisioning_helpers() {
  local repo_dir="$1"
  local helper_script="${repo_dir}/scripts/installer/installer_common.sh"
  if [ ! -f "$helper_script" ]; then
    print_error "Cannot find installer helpers at $helper_script."
    exit 1
  fi
  SCRIPT_DIR="${repo_dir}/scripts/installer"
  # shellcheck source=/dev/null
  source "$helper_script"
  # The run's private kubeconfig (isolate_kubeconfig) goes when the run does.
  trap remove_run_kubeconfig EXIT
  # gke_dns_endpoint_flag, for the credentials fetch before the health checks.
  # shellcheck source=/dev/null
  source "${SCRIPT_DIR}/gke_dns_endpoint.sh"
  # The version floors. On the `curl … | bash` path the guard near the top of
  # this file had no file to read them from and armed no-op stubs instead; the
  # clone has the file, so the real checks replace those stubs here. main then
  # enforces the gcloud and terraform floors immediately afterwards (because
  # MIN_VERSIONS_LOADED is still false), and import_github_pem enforces the Go
  # floor at step 12.
  # shellcheck source=/dev/null
  source "${SCRIPT_DIR}/min_versions.sh"
  print_success "Loaded installer defaults from scripts/installer/installer_common.sh"
}

# Fill in the parameters whose default lives in installer_common.sh. Called
# once, after sourcing, so a flag, an environment variable or an install.env
# value still wins over the shared default.
#
# Every default this installer applies goes through here. The alternative --
# `${PARAM_X:-false}` at each point of use -- is a second copy of the default
# living next to the code that reads it, and two copies drift. It also reads
# as though the value might legitimately be unset at that point, which it
# cannot be: this runs in step 2, before the interview.
# Gives the token minter this install's own key ring, key, GSA and KSA names
# where the operator named none (#3504, #5282): the names its state holds on an
# install that already has a minter, else names derived from the cluster
# (minter_derived_names). Called once project and cluster are settled and
# before anything reads the names: the PEM decision, the interview's
# defaults, and the KMS_KEYRING, KMS_KEY, GITHUB_MINTER_GSA_NAME and
# GITHUB_MINTER_KSA_NAME this run records in install.env, which keep a new
# install's names on later runs.
apply_minter_name_defaults() {
  local project=$1 cluster=$2 names ring key gsa ksa
  names="$(minter_name_defaults "$project" "$cluster")"
  IFS='|' read -r ring key gsa ksa <<<"$names"
  [ "${PARAM_KMS_KEYRING_GIVEN:-false}" = "true" ] || PARAM_KMS_KEYRING="$ring"
  [ "${PARAM_KMS_KEY_GIVEN:-false}" = "true" ] || PARAM_KMS_KEY="$key"
  if [ "${GITHUB_MINTER_GSA_NAME_GIVEN:-false}" != "true" ]; then
    export GITHUB_MINTER_GSA_NAME="$gsa"
  fi
  if [ "${GITHUB_MINTER_KSA_NAME_GIVEN:-false}" != "true" ]; then
    export GITHUB_MINTER_KSA_NAME="$ksa"
  fi
}

# Says whose minter key the interview's key ring and key name, when it exists,
# isn't in this install's state and isn't this install's own (#3504), and asks
# before adopting it: a yes records MINTER_SHARED_KEY for that one key, which
# lifecycle.sh's adoption step honours. A key with no owner labels whose names
# were given explicitly is adopted as this install's own (MINTER_ADOPT_KEY).
# Without a terminal to ask at, refuses
# here, before anything is provisioned, rather than at the apply. A key that is
# absent or can't be described is left to lifecycle.sh's own check.
confirm_minter_key_owner() {
  local ring=$1 key=$2 location=$3 project=$4 cluster=$5
  local namespace="${NAMESPACE:-$DEFAULT_NAMESPACE}" names state_ring="" state_key="" owner rc=0 answer=""
  [ "${MINTER_SHARED_KEY:-}" = "${ring}/${key}" ] && return 0
  names="$(tf_state_minter_names "$project" "$cluster" 2>/dev/null)" || names=""
  IFS='|' read -r state_ring state_key _ <<<"$names"
  [ "${state_ring}/${state_key}" = "${ring}/${key}" ] && return 0
  owner="$(minter_key_owner "$ring" "$key" "$location" "$project")" || rc=$?
  case "$rc" in
    1) return 0 ;;
    2) print_warning "Could not read the owner labels of Cloud KMS key ${ring}/${key}; the apply checks again before adopting it."
       return 0 ;;
  esac
  [ "$owner" = "${cluster}/${namespace}" ] && return 0
  # A key with no owner labels that this run was named explicitly (KMS_KEYRING
  # and KMS_KEY, from install.env, the environment or the flags) is a choice,
  # not the silent default adoption the labels exist to stop: it is adopted as
  # this install's own, and the apply labels it. Labels win over a name: a key
  # another install's labels claim is refused below whatever named it.
  if [ -z "$owner" ] && [ "${PARAM_KMS_KEYRING_GIVEN:-false}" = "true" ] && [ "${PARAM_KMS_KEY_GIVEN:-false}" = "true" ]; then
    print_info "Cloud KMS key ${ring}/${key} carries no owner labels and was named explicitly, so this install adopts it as its own; the apply labels it."
    export MINTER_ADOPT_KEY="${ring}/${key}"
    return 0
  fi
  if [ -n "$owner" ]; then
    print_warning "Cloud KMS key ${ring}/${key} belongs to install ${owner} (its owner labels), not this one (${cluster}/${namespace})."
  else
    print_warning "Cloud KMS key ${ring}/${key} exists and carries no owner labels, so it may be another install's."
  fi
  print_info "Adopting it would put that install's App key in this install's state, where a destroy here schedules its versions for destruction."
  if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
    print_error "Set KMS_KEYRING and KMS_KEY to names of this install's own, or set MINTER_SHARED_KEY=${ring}/${key} to share this key on purpose."
    return 1
  fi
  prompt_read "Share this key on purpose? (y/N)" answer "n"
  case "$answer" in
    [yY]*)
      export MINTER_SHARED_KEY="${ring}/${key}"
      print_info "Sharing ${ring}/${key} on purpose; recorded as MINTER_SHARED_KEY."
      return 0 ;;
    *)
      print_error "Choose other key ring and key names (KMS_KEYRING, KMS_KEY, or --kms-keyring and --kms-key) and re-run."
      return 1 ;;
  esac
}

resolve_shared_defaults() {
  normalize_gitops_repo_vars
  PARAM_MODEL_PROVIDER="${PARAM_MODEL_PROVIDER:-$DEFAULT_MODEL_PROVIDER}"
  PARAM_REGISTRY_PREFIX="${PARAM_REGISTRY_PREFIX:-$DEFAULT_REGISTRY_PREFIX}"
  PARAM_PERMISSION_SET="${PARAM_PERMISSION_SET:-$DEFAULT_PERMISSION_SET}"
  # ${VAR-...}, not ${VAR:-...}: an explicit `--enable-gvisor=` sets it to empty, and
  # that has to survive to the validator rather than being read as the default.
  PARAM_ENABLE_GVISOR="${PARAM_ENABLE_GVISOR-$DEFAULT_ENABLE_GVISOR}"
  PARAM_ENABLE_WEBUI="${PARAM_ENABLE_WEBUI:-$DEFAULT_ENABLE_WEBUI}"
  # No PARAM_ENABLE_WEB_CONSOLE, for the reason given below for
  # PARAM_ENABLE_DRIFT_DETECTOR: empty means "this run did not say", which is
  # what lets bootstrap_install_env_file warn only about a flag that was given.
  PARAM_USER_PROFILE_ENABLED="${PARAM_USER_PROFILE_ENABLED:-$DEFAULT_USER_PROFILE_ENABLED}"
  PARAM_MEMORY="${PARAM_MEMORY:-$DEFAULT_MEMORY}"
  PARAM_ENABLE_GOOGLE_CHAT="${PARAM_ENABLE_GOOGLE_CHAT:-$DEFAULT_GOOGLE_CHAT_ENABLED}"
  PARAM_GOOGLE_CHAT_MODE="${PARAM_GOOGLE_CHAT_MODE:-$DEFAULT_GOOGLE_CHAT_MODE}"
  PARAM_CHAT_TOPIC_NAME="${PARAM_CHAT_TOPIC_NAME:-$DEFAULT_CHAT_TOPIC_NAME}"
  PARAM_CHAT_SUB_NAME="${PARAM_CHAT_SUB_NAME:-}"
  # Whether the forge is already settled -- by a flag, install.env, or an
  # install.env that records a GitHub org or App -- so the interview asks only
  # when nothing has said. A re-run of a GitHub install sees no new question.
  PARAM_GITOPS_FORGE_GIVEN="false"
  if [ -n "${PARAM_GITOPS_FORGE:-}" ] || [ -n "${PARAM_GITOPS_ORG:-}" ] || [ -n "${PARAM_GITHUB_APP_ID:-}" ] ||
    [ "${PARAM_GITOPS_HOST_FROM_FLAG:-false}" = "true" ]; then
    PARAM_GITOPS_FORGE_GIVEN="true"
  fi
  PARAM_GITOPS_FORGE="${PARAM_GITOPS_FORGE:-$DEFAULT_GITOPS_FORGE}"
  # Set by ask_gitops_forge when the operator answers that there is no GitOps
  # repository; main's step 8 then skips the repository menu.
  GITOPS_INTERVIEW_DECLINED="false"
  PARAM_GITLAB_TOKEN_SECRET="${PARAM_GITLAB_TOKEN_SECRET:-$(default_gitops_token_secret "$PARAM_GITOPS_FORGE")}"
  # DEFAULT_GITOPS_REPO is a GitHub repository name; a GitLab project or a
  # Bitbucket repository has no default path, so the validator asks for one
  # instead of inventing it.
  if ! gitops_forge_uses_token "$PARAM_GITOPS_FORGE"; then
    PARAM_GITOPS_REPO="${PARAM_GITOPS_REPO:-$DEFAULT_GITOPS_REPO}"
  fi
  # Before the defaults fill the names in, or every name would read as given.
  settle_minter_names_given
  PARAM_KMS_KEYRING="${PARAM_KMS_KEYRING:-$DEFAULT_KMS_KEYRING}"
  PARAM_KMS_KEY="${PARAM_KMS_KEY:-$DEFAULT_KMS_KEY}"
  PARAM_ENABLE_PUBSUB_PLATFORM="${PARAM_ENABLE_PUBSUB_PLATFORM:-$DEFAULT_ENABLE_PUBSUB_PLATFORM}"
  # No PARAM_ENABLE_STOCKOUT_INVESTIGATOR or PARAM_ENABLE_DRIFT_DETECTOR. Empty
  # has to survive this function and reach bootstrap_install_env_file's guard as
  # "nobody chose"; their downstream readers apply
  # DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR and DEFAULT_ENABLE_DRIFT_DETECTOR
  # themselves.
}

# Run a command or function in the background, animating a spinner with elapsed
# time and the command's latest output line. Output is streamed to log_file.
# Falls back to direct execution when stdout is not a terminal (CI, piped logs).
# Returns the command's exit status and leaves error presentation to callers.
run_with_spinner() {
  local msg="$1"
  local log_file="$2"
  shift 2

  if [ ! -t 1 ]; then
    print_info "$msg..."
    local rc=0
    "$@" 2>&1 | tee "$log_file" || rc=${PIPESTATUS[0]}
    return "$rc"
  fi

  # Everything the handler reads is given a value before the handler can run,
  # because `set -u` would otherwise kill it on an unbound variable instead of
  # letting it restore the cursor and reap the job.
  local task_pid=0
  local term_width=0
  local frames=("⠋" "⠙" "⠹" "⠸" "⠼" "⠴" "⠦" "⠧" "⠇" "⠏")
  local frame=0
  local started=$SECONDS
  local status_line=""

  on_spinner_interrupt() {
    local sig="$1"
    trap - INT TERM
    # Reap the children before the job itself. When "$@" is a shell function
    # bash forks a subshell, so task_pid is that subshell and the process doing
    # the work -- terraform, for the dry-run caller -- is its child; signalling
    # only task_pid leaves that child running, detached, against the same
    # .terraform directory the next run reads. Nothing else will clean it up:
    # with job control off bash sets SIGINT to SIG_IGN for `&` children and the
    # disposition survives both fork and exec, so the terminal's own Ctrl-C
    # never reaches either process.
    if [ "$task_pid" -ne 0 ]; then
      pkill -TERM -P "$task_pid" 2>/dev/null || true
      kill -TERM "$task_pid" 2>/dev/null || true
    fi
    tput cnorm 2>/dev/null || true
    printf '\r%*s\r' "$term_width" ''
    if [ -s "$log_file" ]; then
      echo -e "\n  ${C_CYAN}ℹ Interrupted. Command output saved to: ${log_file}${C_RESET}" >&2
    else
      rm -f -- "$log_file"
    fi
    exit "$sig"
  }

  # Armed before the job exists, not after. Arming afterwards leaves a window in
  # which the worker is already running while SIGINT still has its default
  # disposition here: the shell dies, and the worker -- which inherited SIG_IGN
  # for SIGINT as a `&` child -- outlives it with nothing left to reap it.
  trap 'on_spinner_interrupt 130' INT
  trap 'on_spinner_interrupt 143' TERM

  "$@" >"$log_file" 2>&1 &
  task_pid=$!

  term_width="$(get_term_width)"
  # Everything except the status line: two spaces, spinner, message, "(NNNs)",
  # separators. Keep one column spare so the line never wraps.
  local status_width=$((term_width - ${#msg} - 15))
  if [ "$status_width" -lt 10 ]; then
    status_width=10
  fi
  tput civis 2>/dev/null || true
  while kill -0 "$task_pid" 2>/dev/null; do
    # Both of these fork a child, and SIGINT from a terminal goes to the whole
    # foreground group, so on Ctrl-C the child dies of it and the command
    # reports 130. Unguarded under `set -Ee` that fires the ERR trap, and
    # on_error exits the shell before bash dispatches the pending INT trap --
    # so the handler below never runs, the worker is orphaned, the cursor stays
    # hidden, and the cancellation is recorded as a FAILED install report.
    # `|| true` keeps errexit out of the loop and leaves the INT trap the only
    # way out of it.
    status_line="$(tail -n 1 "$log_file" 2>/dev/null | tr -d '\r' | cut -c1-"$status_width")" || status_line=""
    printf '\r  %b%s%b %s %b(%ss)%b %-*s' \
      "$C_CYAN" "${frames[$((frame % 10))]}" "$C_RESET" "$msg" \
      "$C_YELLOW" "$((SECONDS - started))" "$C_RESET" "$status_width" "$status_line"
    frame=$((frame + 1))
    sleep "$SPINNER_INTERVAL_SECS" || true
  done
  tput cnorm 2>/dev/null || true
  printf '\r%*s\r' "$term_width" ''

  trap - INT TERM
  local rc=0
  wait "$task_pid" || rc=$?
  return "$rc"
}

# lifecycle.sh writes two gitignored override files around each `terraform
# import` -- a helm provider placeholder beside the composition and a scope
# resolver pin inside that module's directory -- and removes them on an EXIT
# trap and again at the start of every subcommand, because a lifecycle.sh
# killed by a signal the trap cannot see leaves them behind. The dry run below
# reads the same composition directly, through the checkout acquire_source_repo
# reuses from run to run, and a plan that merged the scope pin would resolve
# every declared selector to no members and preview the removal of the bindings
# those members hold, under a banner calling it what a real run would do. So the
# dry run clears them the way the engine does, through the engine's own
# function, so the file names have one home. Runs in the composition directory
# the caller has cd'd into; the subshell keeps the engine's `set -u`, its `cd`
# and its definitions out of this script. lifecycle.sh is linted on its own.
drop_stale_import_overrides() {
  (
    # shellcheck disable=SC1091
    KUBE_AGENTS_SOURCE_ONLY=true source ./lifecycle.sh
    drop_override
  )
}

# The dry run's Terraform check. At file scope, rather than inside main(), so the
# test suite can source install.sh and drive this exact function instead of its
# own copy of the chain -- a copy asserts that the copy short-circuits, which is
# true of any string. Runs in whatever directory the caller has cd'd into.
#
# The && is load-bearing: `terraform validate` against an uninitialised directory
# reports init's failure as a configuration error, so an unchained pair blames
# the composition for what is really a provider download that did not happen.
validate_tf_config() {
  terraform init -backend=false -input=false &&
    terraform validate
}

# Wait for one deployment to roll out, animating a spinner with the elapsed time
# and kubectl's own latest progress line. Falls back to plain streaming output
# when stdout is not a terminal (CI, piped logs). Returns kubectl's exit status.
wait_for_rollout() {
  local deployment="$1"
  local namespace="$2"
  local timeout_secs="$3"
  local context="${4:-}"

  local ctx_flag=()
  if [ -n "$context" ]; then
    ctx_flag=(--context "$context")
  fi

  local started=$SECONDS
  local log_file=""
  log_file="$(mktemp -t kube-agents-rollout.XXXXXX)"

  local rc=0
  # ${ctx_flag[@]+...}: empty without a context, and macOS's bash 3.2 treats
  # an empty array expansion as unbound under `set -u`.
  run_with_spinner "$deployment" "$log_file" \
    kubectl rollout status "deployment/${deployment}" -n "$namespace" ${ctx_flag[@]+"${ctx_flag[@]}"} --timeout="${timeout_secs}s" || rc=$?

  # Published for the caller's failure message. How long the wait actually ran is
  # the diagnostic: a ProgressDeadlineExceeded that comes back in seconds is a
  # different problem from one that used the whole budget, and the timeout
  # constant cannot tell them apart.
  ROLLOUT_ELAPSED_SECS=$((SECONDS - started))

  if [ "$rc" -eq 0 ]; then
    print_success "$deployment rolled out in ${ROLLOUT_ELAPSED_SECS}s"
  elif [ -t 1 ]; then
    # Only the spinner branch withholds the command's output. The non-TTY branch
    # of run_with_spinner has already streamed it through tee, so echoing the
    # tail there prints the same failure twice -- and on stdout, since the 2>&1
    # that branch needs has already folded kubectl's stderr into it.
    tail -n 3 "$log_file" 2>/dev/null | tr -d '\r' | while IFS= read -r line; do
      [ -n "$line" ] && print_info "$line"
    done
  fi
  rm -f -- "$log_file"
  return "$rc"
}

# Wait for a Deployment object to exist, ahead of waiting for it to roll out.
# `kubectl rollout status` on a Deployment that is not there yet fails
# immediately rather than waiting, and the operator writes the agent's after the
# apply returns — later still when it has a RuntimeClass to resolve first. This
# is the difference between "the operator has not got to it" and "the operator
# refuses to create it", which is worth the wait to tell apart.
wait_for_deployment_object() {
  local deployment="$1"
  local namespace="$2"
  local timeout_secs="$3"
  local context="${4:-}"

  local ctx_flag=()
  if [ -n "$context" ]; then
    ctx_flag=(--context "$context")
  fi

  local deadline=$((SECONDS + timeout_secs))
  # ${ctx_flag[@]+...}: as in wait_for_rollout, for bash 3.2.
  while ! kubectl get deployment "$deployment" -n "$namespace" ${ctx_flag[@]+"${ctx_flag[@]}"} >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      return 1
    fi
    sleep "$DEPLOYMENT_POLL_INTERVAL_SECS"
  done
  return 0
}

has_controlling_tty() {
  [ -c /dev/tty ] && ( : </dev/tty ) 2>/dev/null
}

# Safe prompt helper: supports non-interactive mode and /dev/tty fallback
prompt_read() {
  local prompt_text="$1"
  local var_name="$2"
  local default_val="${3:-}"
  local secret_mode="${4:-false}"
  # What "[default: …]" shows, when the stored value reads badly (a 40-character
  # SHA) or does not read at all (an empty list) but must still be what an empty
  # answer selects. Supplying a label also makes the hint appear for an empty default.
  local default_label="${5:-}"

  # Non-interactive mode override
  if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
    local current_val="${!var_name:-}"
    if [ -n "$current_val" ]; then
      printf -v "$var_name" '%s' "$current_val"
    else
      printf -v "$var_name" '%s' "$default_val"
    fi
    if [ "$secret_mode" = "true" ]; then
      print_info "Auto-selected ($var_name): [REDACTED]"
    else
      print_info "Auto-selected ($var_name): ${!var_name}"
    fi
    return 0
  fi

  if [ -n "$default_val" ] || [ -n "$default_label" ]; then
    prompt_text="$prompt_text [default: ${C_BOLD}${default_label:-$default_val}${C_RESET}]: "
  else
    prompt_text="$prompt_text: "
  fi

  local input_val=""
  echo -ne "${C_CYAN}${prompt_text}${C_RESET}" >/dev/tty
  if [ "$secret_mode" = "true" ]; then
    read -r -s input_val </dev/tty
    echo "" >/dev/tty
  else
    read -r input_val </dev/tty
  fi

  if [ -z "$input_val" ] && [ -n "$default_val" ]; then
    printf -v "$var_name" '%s' "$default_val"
  else
    printf -v "$var_name" '%s' "$input_val"
  fi
}

prompt_menu() {
  local prompt_text="$1"
  shift
  local options=("$@")
  local var_name="${options[${#options[@]}-1]}"
  unset 'options[${#options[@]}-1]'

  # The option an empty answer selects. A caller that has already worked out
  # which option matches the loaded configuration pre-sets the choice variable,
  # and pressing enter then keeps that setting instead of reverting it to option
  # 1. Anything that is not an option number falls back to 1, so a caller that
  # sets nothing behaves exactly as before.
  local default_choice="${!var_name:-1}"
  if ! [[ "$default_choice" =~ ^[0-9]+$ ]] ||
    [ "$default_choice" -lt 1 ] || [ "$default_choice" -gt "${#options[@]}" ]; then
    default_choice=1
  fi
  # Canonical digits on this exit too, so a preset "04" and a typed "04"
  # store the same answer.
  default_choice=$((10#$default_choice))

  if [ "$PARAM_NON_INTERACTIVE" = "true" ]; then
    printf -v "$var_name" '%s' "$default_choice"
    print_info "Auto-selected option ($var_name): $default_choice"
    return 0
  fi

  if has_controlling_tty; then
    echo -e "\n${C_BOLD}$prompt_text${C_RESET}" >/dev/tty
    for i in "${!options[@]}"; do
      echo -e "  ${C_YELLOW}$((i+1)))${C_RESET} ${options[$i]}" >/dev/tty
    done
  else
    echo -e "\n${C_BOLD}$prompt_text${C_RESET}"
    for i in "${!options[@]}"; do
      echo -e "  ${C_YELLOW}$((i+1)))${C_RESET} ${options[$i]}"
    done
  fi

  local choice=""
  while true; do
    prompt_read "Select an option (1-${#options[@]})" choice "$default_choice"
    if [[ "$choice" =~ ^[0-9]+$ ]] && [ "$choice" -ge 1 ] && [ "$choice" -le "${#options[@]}" ]; then
      # Canonical digits: callers compare the answer as a string (`case`,
      # `=`), and "04" is within bounds but is not "4".
      printf -v "$var_name" '%s' "$((10#$choice))"
      break
    else
      print_error "Invalid selection. Please enter a number between 1 and ${#options[@]}." >/dev/tty
    fi
  done
}

# How long each deployment gets to report ready in the post-install health check.
ROLLOUT_TIMEOUT_SECS=300

# How long each deployment gets to exist at all before that check calls it
# missing. The operator creates the agent Deployment asynchronously and, when a
# RuntimeClass is asked for, only after that RuntimeClass resolves — retrying on
# a 30s requeue (validateRuntimeClass in
# k8s-operator/internal/controller/platformagent_controller.go). Three requeues
# is the budget: below one, "not yet" and "never" are indistinguishable.
DEPLOYMENT_APPEAR_TIMEOUT_SECS=90
DEPLOYMENT_POLL_INTERVAL_SECS=5

# The Service GKE creates once the managed-OTel scope is set, and the answer
# the operator records on the PlatformAgent while it has not found one
# (managedOTelEndpoint and otlpSourceNone in
# k8s-operator/internal/controller/telemetry.go).
MANAGED_OTEL_COLLECTOR_SERVICE="opentelemetry-collector"
MANAGED_OTEL_COLLECTOR_NAMESPACE="gke-managed-otel"
OTLP_SOURCE_NONE="None"
OTLP_SOURCE_JSONPATH='{.items[*].status.telemetry.otlpEndpointSource}'
# How long GKE gets to create that Service after the scope update returns, and
# how long the restarted operator gets to take the leader lease, probe and
# record the collector.
MANAGED_OTEL_COLLECTOR_TIMEOUT_SECS=300
OTEL_DISCOVERY_SETTLE_TIMEOUT_SECS=180
# How long an empty read of that status is retried before the step gives up:
# one failed kubectl call, or an operator that has probed but not yet written
# status, should not skip the restart.
OTLP_SOURCE_READ_TIMEOUT_SECS=90

# Number of projects listed in the interactive project picker. Accounts with
# more projects than this can still type an ID that the list does not show.
PROJECT_LIST_LIMIT=5

# GCP project IDs are 6-30 characters, start with a lowercase letter, and hold
# only lowercase letters, digits, and hyphens. A valid ID is never all digits,
# so a numeric answer is unambiguously a menu index.
is_valid_project_id() {
  local id="${1:-}"
  # Legacy domain-scoped IDs ("example.com:my-project") keep the same rules on
  # each side of the colon.
  if [[ "$id" == *:* ]]; then
    [[ "${id%%:*}" =~ ^[a-z0-9][a-z0-9.-]*[a-z0-9]$ ]] || return 1
    id="${id#*:}"
  fi
  [[ "$id" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]]
}

# Interactive GCP project picker. Accepts either a menu number or a project ID
# typed in full, so an account whose project is missing from the truncated list
# is not stuck. Stores the result in the variable named by $1.
select_gcp_project() {
  local dest_var="$1"
  local current_proj="${2:-}"
  local listed=""
  local ids=()
  local labels=()
  local p_id="" p_name="" idx=0

  print_info "Fetching available GCP projects from your account..."
  listed=$(gcloud projects list --sort-by=projectId \
    --format="value(projectId,name)" --limit="$PROJECT_LIST_LIMIT" 2>/dev/null || echo "")

  # The active project leads the menu even when it falls outside the listing.
  if [ -n "$current_proj" ]; then
    ids+=("$current_proj")
    labels+=("$current_proj ${C_GREEN}[active]${C_RESET}")
  fi
  while IFS=$'\t' read -r p_id p_name; do
    if [ -n "$p_id" ] && [ "$p_id" != "$current_proj" ]; then
      ids+=("$p_id")
      if [ -n "$p_name" ] && [ "$p_name" != "$p_id" ]; then
        labels+=("$p_id ($p_name)")
      else
        labels+=("$p_id")
      fi
    fi
  done <<< "$listed"

  if [ "${#ids[@]}" -eq 0 ]; then
    prompt_read "Target GCP Project ID" "$dest_var" "$current_proj"
    return 0
  fi

  local sink="/dev/stdout"
  if has_controlling_tty; then
    sink="/dev/tty"
  fi
  {
    echo -e "\n${C_BOLD}Select target GCP Project:${C_RESET}"
    for idx in "${!labels[@]}"; do
      echo -e "  ${C_YELLOW}$((idx+1)))${C_RESET} ${labels[$idx]}"
    done
    if [ "$(printf '%s\n' "$listed" | grep -c '[^[:space:]]')" -ge "$PROJECT_LIST_LIMIT" ]; then
      echo -e "  ${C_CYAN}ℹ Showing the first ${PROJECT_LIST_LIMIT} projects — type a project ID to use one that is not listed.${C_RESET}"
    fi
  } > "$sink"

  local answer=""
  while true; do
    prompt_read "Select a number, or type a GCP Project ID" answer "${ids[0]}"
    if [[ "$answer" =~ ^[0-9]+$ ]]; then
      if [ "$answer" -ge 1 ] && [ "$answer" -le "${#ids[@]}" ]; then
        printf -v "$dest_var" '%s' "${ids[$((answer-1))]}"
        return 0
      fi
      print_error "Invalid selection. Enter a number between 1 and ${#ids[@]}, or type a project ID."
    elif is_valid_project_id "$answer"; then
      printf -v "$dest_var" '%s' "$answer"
      return 0
    else
      print_error "'$answer' is neither a menu number nor a valid GCP project ID (6-30 characters: lowercase letters, digits, hyphens)."
    fi
  done
}

# Auto-install missing CLI tool if possible
auto_install_tool() {
  local tool="$1"
  print_warning "Missing required CLI tool: $tool"

  if [ "$PARAM_DRY_RUN" = "true" ]; then
    print_error "Dry-run validation will not install missing tools. Install '$tool' and retry."
    exit 1
  fi

  if [ "$PARAM_NON_INTERACTIVE" = "true" ]; then
    print_info "Non-interactive mode: Auto-installing $tool..."
    local install_choice="y"
  else
    local install_choice=""
    prompt_read "Attempt automatic installation of '$tool'? (y/N)" install_choice "y"
  fi

  if [[ "$install_choice" =~ ^[Yy]$ ]]; then
    if command -v brew >/dev/null 2>&1; then
      print_info "Installing $tool via Homebrew..."
      if [ "$tool" = "terraform" ]; then
        # homebrew-core disabled the terraform formula after the licence
        # change; HashiCorp's tap is the supported source.
        brew install hashicorp/tap/terraform || true
      elif [ "$tool" = "gke-gcloud-auth-plugin" ]; then
        if command -v gcloud >/dev/null 2>&1; then
          gcloud components install gke-gcloud-auth-plugin -q || true
        fi
      else
        brew install "$tool" || true
      fi
    elif command -v apt-get >/dev/null 2>&1; then
      print_info "Installing $tool via apt..."
      if [ "$tool" = "terraform" ]; then
        # Stock apt has no terraform package; add HashiCorp's repository the
        # way their docs prescribe.
        type -p curl >/dev/null || sudo apt-get install curl -y
        type -p gpg >/dev/null || sudo apt-get install gnupg -y
        curl -fsSL https://apt.releases.hashicorp.com/gpg | sudo gpg --yes --dearmor -o /usr/share/keyrings/hashicorp-archive-keyring.gpg
        # shellcheck disable=SC1091  # /etc/os-release exists on every apt host; shellcheck cannot follow it
        echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/hashicorp-archive-keyring.gpg] https://apt.releases.hashicorp.com $(. /etc/os-release && echo "$VERSION_CODENAME") main" | sudo tee /etc/apt/sources.list.d/hashicorp.list > /dev/null
        sudo apt-get update >/dev/null 2>&1 || true
        sudo apt-get install terraform -y || true
      elif [ "$tool" = "gh" ]; then
        type -p curl >/dev/null || sudo apt-get install curl -y
        curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | sudo dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg 2>/dev/null
        sudo chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg
        echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list > /dev/null
        sudo apt-get install gh -y || true
      elif [ "$tool" = "gke-gcloud-auth-plugin" ]; then
        sudo apt-get update >/dev/null 2>&1 || true
        sudo apt-get install -y google-cloud-cli-gke-gcloud-auth-plugin 2>/dev/null || \
          sudo apt-get install -y gke-gcloud-auth-plugin 2>/dev/null || \
          (command -v gcloud >/dev/null 2>&1 && gcloud components install gke-gcloud-auth-plugin -q) || true
      elif [ "$tool" = "go" ]; then
        sudo apt-get update >/dev/null 2>&1 || true
        if ! sudo apt-get install -y golang-go 2>/dev/null; then
          sudo apt-get install -y golang 2>/dev/null || true
        fi
      else
        sudo apt-get update >/dev/null 2>&1 || true
        sudo apt-get install -y "$tool" || true
      fi
    elif command -v gcloud >/dev/null 2>&1 && [ "$tool" = "gke-gcloud-auth-plugin" ]; then
      gcloud components install gke-gcloud-auth-plugin -q || true
    else
      print_error "Could not auto-install $tool. Package manager not recognized."
    fi
  fi

  if command -v "$tool" >/dev/null 2>&1; then
    print_success "CLI tool '$tool' installed successfully!"
  else
    print_error "Tool '$tool' is still missing. Please install $tool manually."
    exit 1
  fi
}

# Generate Machine-Readable JSON Report for AI Agents. A report written before
# the interview decided a setting says so -- null for gvisor_enabled, empty for
# memory_mode -- rather than restating a default the run never applied.
write_json_report() {
  local status="$1"
  # KUBE_AGENTS_INSTALL_REPORT_FILE is for tests.
  local report_file="${KUBE_AGENTS_INSTALL_REPORT_FILE:-/tmp/kube-agents-install-report.json}"
  local timestamp
  timestamp=$(date -u +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || echo "2026-08-05T00:00:00Z")

  local report_gitops_repo=""
  if gitops_forge_uses_token "${GITOPS_FORGE:-github}" && [ -n "${GITOPS_REPO:-}" ]; then
    report_gitops_repo="$(gitops_repo_url)"
  elif [ -n "${github_org:-}" ] && [ -n "${github_repo:-}" ]; then
    report_gitops_repo="https://${GITOPS_HOST:-github.com}/${github_org}/${github_repo}"
  fi

  cat << EOF > "$report_file"
{
  "status": "$(json_escape "$status")",
  "dry_run": ${PARAM_DRY_RUN},
  "generate_only": ${PARAM_GENERATE_ONLY},
  "non_interactive": ${PARAM_NON_INTERACTIVE},
  "project_id": "$(json_escape "${project_id:-}")",
  "project_number": "$(json_escape "${project_number:-}")",
  "cluster_name": "$(json_escape "${cluster_name:-}")",
  "cluster_mode": "$(json_escape "${TFVARS_CLUSTER_MODE:-${cluster_mode:-}}")",
  "region": "$(json_escape "${region:-}")",
  "model_provider": "$(json_escape "${model_provider:-}")",
  "permission_set": "$(json_escape "${permission_set:-}")",
  "gvisor_enabled": ${enable_gvisor:-null},
  "memory_mode": "$(json_escape "${memory_mode:-}")",
  "${NETWORK_POLICY_REPORT_FIELD}": "$(json_escape "${NETWORK_POLICY_ENFORCEMENT:-}")",
  "gitops_repo": "$(json_escape "$report_gitops_repo")",
  "install_env_file": "$(json_escape "${INSTALL_ENV_FILE:-}")",
  "timestamp": "$(json_escape "$timestamp")"
}
EOF
  print_success "Machine-readable report written to: ${C_BOLD}${report_file}${C_RESET}"
}

# ─── Terraform Engine ─────────────────────────────────────────────────────────
# The install engine is terraform/examples/full-install driven through its
# lifecycle.sh (which adopts undeletable KMS resources before every apply).
# State lives in a GCS bucket derived from the install coordinates — see
# installer_common.sh's tf_state_bucket/tf_state_prefix — so uninstall.sh and
# upgrade.sh can find it from a fresh clone.
tf_compose_dir() {
  echo "${1}/terraform/examples/full-install"
}

# Evaluates PIPESTATUS after a pipeline guarded with `|| ps=("${PIPESTATUS[@]}")`.
# Dispatches to on_error with the primary command name instead of the trailing tee.
handle_pipeline_status() {
  local primary_cmd="$1"
  local log_file="$2"
  local rc_primary="${3:-0}"
  local rc_tee="${4:-0}"

  if [ "$rc_primary" -ne 0 ]; then
    on_error "$rc_primary" "$LINENO" "$primary_cmd"
  elif [ "$rc_tee" -ne 0 ]; then
    on_error "$rc_tee" "$LINENO" "tee \"$log_file\""
  fi
}

# Prints out-of-Terraform prerequisites, lifecycle commands with state bucket
# and prefix, and post-apply steps when running with --generate-only.
print_generate_only_handoff() {
  local repo_dir="$1" project_id="$2" cluster_name="$3" region="$4" tfvars_file="$5"
  local kms_loc key_resource keyring key minter_keyring minter_key state_bkt state_pfx

  kms_loc="$(derive_kms_location "$region")"
  keyring="${GKE_DB_KMS_KEYRING:-$DEFAULT_GKE_DB_KMS_KEYRING}"
  key="${GKE_DB_KMS_KEY:-$DEFAULT_GKE_DB_KMS_KEY}"
  key_resource="projects/${project_id}/locations/${kms_loc}/keyRings/${keyring}/cryptoKeys/${key}"
  minter_keyring="${KMS_KEYRING:-$DEFAULT_KMS_KEYRING}"
  minter_key="${KMS_KEY:-$DEFAULT_KMS_KEY}"
  state_bkt="$(tf_state_bucket)"
  state_pfx="$(tf_state_prefix)"

  print_step "Generation Complete — Operator Handoff"
  print_success "Configuration generated and validated without touching GCP resources."
  echo ""
  echo -e "  • ${C_CYAN}Install configuration:${C_RESET} ${INSTALL_ENV_FILE}"
  echo -e "  • ${C_CYAN}Terraform input:${C_RESET} ${tfvars_file}"
  echo ""
  echo -e "${C_BOLD}Next steps for the operator to apply manually:${C_RESET}"
  echo ""
  echo -e "${C_BOLD}1. Out-of-Terraform prerequisites (run if applicable to your cluster):${C_RESET}"
  echo -e "  • ${C_CYAN}CMEK Database Encryption (pre-existing cluster without CMEK):${C_RESET}"
  echo -e "    # Note: the two KMS create commands report ALREADY_EXISTS on a re-run, which is safe to ignore."
  echo -e "    gcloud services enable cloudkms.googleapis.com --project=${project_id}"
  echo -e "    gcloud kms keyrings create ${keyring} --location=${kms_loc} --project=${project_id}"
  echo -e "    gcloud kms keys create ${key} --keyring=${keyring} --location=${kms_loc} --purpose=encryption --project=${project_id}"
  echo -e "    gcloud beta services identity create --service=container.googleapis.com --project=${project_id}"
  echo -e "    gcloud kms keys add-iam-policy-binding ${key} --keyring=${keyring} --location=${kms_loc} \\\\"
  echo -e "      --member=\"serviceAccount:service-\$(gcloud projects describe ${project_id} --format='value(projectNumber)')@container-engine-robot.iam.gserviceaccount.com\" \\\\"
  echo -e "      --role=\"roles/cloudkms.cryptoKeyEncrypterDecrypter\" --project=${project_id} --quiet"
  echo -e "    gcloud container clusters update ${cluster_name} --location ${region} --database-encryption-key=${key_resource} --project ${project_id}"
  echo ""
  echo -e "  • ${C_CYAN}Workload Identity Pool (pre-existing Standard cluster):${C_RESET}"
  echo -e "    # Note: Migrating node pools to GKE_METADATA recreates nodes and restarts workloads."
  echo -e "    gcloud container clusters update ${cluster_name} --location ${region} --project ${project_id} --workload-pool=${project_id}.svc.id.goog"
  echo -e "    gcloud container node-pools update <node-pool> --cluster=${cluster_name} --location=${region} --project=${project_id} --workload-metadata=GKE_METADATA"
  echo ""
  echo -e "  • ${C_CYAN}NetworkPolicy Enforcement (pre-existing cluster without Dataplane V2):${C_RESET}"
  if [ "${NETWORK_POLICY_ENFORCEMENT:-}" = "$NP_ENFORCEMENT_ABSENT_ACCEPTED" ]; then
    echo -e "    # Nothing to run: this run accepted installing without enforcement, and the generated"
    echo -e "    # terraform.tfvars carries accept_no_network_policy = true. Every NetworkPolicy kube-agents"
    echo -e "    # ships will be inert, the agent sandbox's included. To enforce instead, run the two commands"
    echo -e "    # below and set accept_no_network_policy = false (ACCEPT_NO_NETWORK_POLICY in install.env)."
  else
    echo -e "    # Note: Enabling Calico may recreate nodes and restart workloads."
  fi
  echo -e "    gcloud container clusters update ${cluster_name} --location ${region} --project ${project_id} --update-addons=NetworkPolicy=ENABLED"
  echo -e "    gcloud container clusters update ${cluster_name} --location ${region} --project ${project_id} --enable-network-policy"
  if [ "${NETWORK_POLICY_ENFORCEMENT:-}" != "$NP_ENFORCEMENT_ABSENT_ACCEPTED" ]; then
    echo -e "    # Or leave the cluster as it is: accept_no_network_policy = true in terraform.tfvars (what --accept-no-network-policy"
    echo -e "    # writes) installs without enforcement; every NetworkPolicy kube-agents ships is then inert, the agent sandbox's included."
  fi
  echo ""
  echo -e "  • ${C_CYAN}GitHub App PEM Import (before apply, when GitOps minter is enabled):${C_RESET}"
  echo -e "    # Note: the two create commands report ALREADY_EXISTS on a re-run, which is safe to ignore."
  echo -e "    gcloud services enable cloudkms.googleapis.com --project=${project_id}"
  echo -e "    gcloud kms keyrings create ${minter_keyring} --location=${kms_loc} --project=${project_id}"
  echo -e "    gcloud kms keys create ${minter_key} --keyring=${minter_keyring} --location=${kms_loc} \\\\"
  echo -e "      --purpose=asymmetric-signing --default-algorithm=rsa-sign-pkcs1-2048-sha256 \\\\"
  echo -e "      --import-only --skip-initial-version-creation --protection-level=software \\\\"
  echo -e "      --labels=kube-agents-cluster=${cluster_name},kube-agents-namespace=${NAMESPACE:-$DEFAULT_NAMESPACE} --project=${project_id}"
  echo -e "    git clone --depth 1 --branch ${MINTY_CLI_GIT_TAG} ${MINTY_CLI_REPO_URL} ${MINTY_CLI_MANUAL_CLONE_DIR}"
  echo -e "    (cd ${MINTY_CLI_MANUAL_CLONE_DIR} && go run ./cmd/minty tools import-pk -project-id=${project_id} -location=${kms_loc} -key-ring=${minter_keyring} -key=${minter_key} -private-key=@<path-to-pem>)"
  echo ""
  echo -e "${C_BOLD}2. Apply via lifecycle.sh (remote state in GCS):${C_RESET}"
  echo -e "  # On an existing install only: first apply the chart's CRDs through the install's own context,"
  echo -e "  # never the current one. Neither Helm nor lifecycle.sh upgrades them, and a field the served"
  echo -e "  # schema lacks is otherwise pruned from the PlatformAgent for good."
  echo -e "  gcloud container clusters get-credentials ${cluster_name} --location ${region} --project ${project_id}"
  echo -e "  # From a release before 0.32.0, first set spec.mode to today on each PlatformAgent that the next line"
  echo -e "  # lists with MODE <none>, as the installer does: the new CRD defaults it to next, which the running operator acts on."
  echo -e "  kubectl --context $(gke_context_name) get ${PLATFORM_AGENT_CRD_NAME} --all-namespaces -o custom-columns=NAMESPACE:.metadata.namespace,NAME:.metadata.name,MODE:.spec.mode"
  echo -e "  kubectl --context $(gke_context_name) patch ${PLATFORM_AGENT_CRD_NAME} <name> -n <namespace> --type=merge -p '${PLATFORM_AGENT_MODE_TODAY_PATCH}'"
  echo -e "  kubectl --context $(gke_context_name) apply --server-side --force-conflicts -f ${repo_dir}/charts/kube-agents/crds/"
  if [ -n "$(scope_selector_apis)" ]; then
    echo -e "  # The plan $(scope_selector_apis_reason) by reading APIs the apply below is what"
    echo -e "  # enables, so on a first install enable them first, or the plan is refused:"
    echo -e "  gcloud services enable $(scope_selector_apis) --project=${project_id}"
  fi
  echo -e "  cd ${repo_dir}/terraform/examples/full-install"
  local sizing_prefix=""
  if [ -n "${TF_VAR_sizing_profile:-}" ]; then
    sizing_prefix="TF_VAR_sizing_profile=$(printf '%q' "$TF_VAR_sizing_profile") "
  fi
  echo -e "  KUBE_AGENTS_STATE_BUCKET=\"${state_bkt}\" KUBE_AGENTS_STATE_PREFIX=\"${state_pfx}\" ${sizing_prefix}./lifecycle.sh apply"
  echo -e "  # The live-scope check does not run here. On an existing install, a scope the PlatformAgent"
  echo -e "  # carries that the SCOPE_* keys in install.env do not declare (SCOPE_PROJECTS, SCOPE_FOLDERS,"
  echo -e "  # SCOPE_ORGANIZATIONS, SCOPE_SHARED_VPC_HOSTS, SCOPE_METRICS_SCOPES, SCOPE_MAX_PROJECTS and the two exclusions)"
  echo -e "  # is replaced by this apply, and the reconcile"
  echo -e "  # retires what it drops; read spec.scope off the PlatformAgent and record it first."
  if [[ "${SCOPE_FOLDERS:-}${SCOPE_ORGANIZATIONS:-}" == *[![:space:],]* ]]; then
    echo -e "  # The scope container preflight above does not refuse on this route: this apply binds the"
    echo -e "  # declared folder or organisation with whatever credentials run it, which need setIamPolicy"
    echo -e "  # on the container, and a warning above, if any, says what this identity could not."
  fi
  echo ""
  echo -e "${C_BOLD}3. Out-of-Terraform post-apply steps (if creating a new cluster):${C_RESET}"
  echo -e "  • ${C_CYAN}Managed OpenTelemetry Scope:${C_RESET}"
  echo -e "    gcloud container clusters update ${cluster_name} --location ${region} --project ${project_id} --managed-otel-scope=COLLECTION_AND_INSTRUMENTATION_COMPONENTS"
  # A GitHub Enterprise Server's private CA: a run that applies writes the
  # Secret and restarts the minter after the apply; this route does neither.
  local step=4
  if [ "${GITOPS_FORGE:-github}" = "github" ] && [ -n "${GITOPS_HOST:-}" ] && [ -n "${GITOPS_CA_SECRET:-}" ]; then
    local ns="${NAMESPACE:-$DEFAULT_NAMESPACE}"
    echo -e "${C_BOLD}${step}. After the apply, the GitHub Enterprise Server CA (any cluster):${C_RESET}"
    echo -e "    kubectl create secret generic ${GITOPS_CA_SECRET} -n ${ns} --from-file=ca.crt=<path-to-ca.pem> --dry-run=client -o yaml | kubectl apply --server-side -f -"
    echo -e "    kubectl rollout restart deployment/${GITHUB_MINTER_DEPLOYMENT} -n ${ns}"
    step=$((step + 1))
  fi
  if is_truthy "${GOOGLE_CHAT_ENABLED:-}" || is_truthy "${SLACK_ENABLED:-}"; then
    echo -e "${C_BOLD}${step}. After the apply, the chat app's setup checklist (settings no apply can make):${C_RESET}"
    print_chat_checklist_commands
  fi
}


# Runs lifecycle.sh apply against the generated terraform.tfvars. Reads the
# install coordinates from the environment (load install.env first).
run_lifecycle_apply() {
  local repo_dir="$1"
  local log_file="$2"
  local -a ps=()
  (
    cd "$(tf_compose_dir "$repo_dir")"
    export KUBE_AGENTS_STATE_BUCKET="${KUBE_AGENTS_STATE_BUCKET:-$DEFAULT_KUBE_AGENTS_STATE_BUCKET}"
    export KUBE_AGENTS_STATE_PREFIX
    KUBE_AGENTS_STATE_PREFIX="$(tf_state_prefix)"
    # An explicit --enable-gvisor=false, or "No" picked at the interview's
    # gVisor prompt, is the confirmation lifecycle.sh's guard_gvisor_pool_teardown
    # asks for before it destroys a live gVisor pool. A value that only came from
    # install.env is not: that is the line a lost or wrong file gets wrong.
    # ENABLE_GVISOR, not PARAM_ENABLE_GVISOR: the interview's answer reaches
    # only the former (exported with the rest of the run's configuration).
    if [ "${PARAM_ENABLE_GVISOR_EXPLICIT:-}" = "true" ] && [ "${ENABLE_GVISOR:-}" = "false" ]; then
      export KUBEAGENTS_ALLOW_NODE_POOL_DESTROY=true
    fi
    ./lifecycle.sh apply -auto-approve -input=false
  # tee ignores SIGINT (-i) for the reason lifecycle.sh's run_apply gives for
  # its own: Ctrl-C reaches every process in the foreground group, and
  # Terraform saves state and releases the lock only while it can still print.
  # A tee that died of the signal would close the pipe under lifecycle.sh, and
  # SIGPIPE would end the apply before that shutdown finished.
  ) 2>&1 | tee -i "$log_file" || ps=("${PIPESTATUS[@]}")

  # ${ps[@]+"${ps[@]}"}: empty on a clean apply, and macOS's bash 3.2 treats an
  # empty array expansion as unbound under `set -u`.
  handle_pipeline_status "./lifecycle.sh apply -auto-approve -input=false" "$log_file" ${ps[@]+"${ps[@]}"}
}

# CMEK on a pre-existing cluster is the one create-path behaviour Terraform
# cannot express: a data source cannot mutate the cluster it reads. Ensures
# the keyring/key and the GKE service agent's binding, then updates the
# cluster, and skips clusters that are already encrypted, do
# not exist yet (Terraform creates those encrypted), or where the operator
# explicitly allowed unencrypted secrets.
ensure_existing_cluster_cmek() {
  local project_id="$1" cluster_name="$2" region="$3"
  local enc_state
  enc_state=$(gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="value(databaseEncryption.state)" 2>/dev/null || echo "")
  [ -n "$enc_state" ] || return 0
  if is_valid_cmek_encryption_state "$enc_state"; then
    print_success "Existing cluster '$cluster_name' already has CMEK database encryption ($enc_state)."
    return 0
  fi
  if is_truthy "${ALLOW_UNENCRYPTED_SECRETS:-false}"; then
    print_warning "Existing cluster '$cluster_name' has no CMEK encryption ('$enc_state'), but ALLOW_UNENCRYPTED_SECRETS=true is set. Skipping."
    return 0
  fi

  # The same two keys the generator writes into terraform.tfvars as
  # kms_keyring_name / kms_key_name, so a cluster this step encrypts and one
  # the gke-cluster module creates never end up on different keys.
  local kms_location keyring="${GKE_DB_KMS_KEYRING:-$DEFAULT_GKE_DB_KMS_KEYRING}" key="${GKE_DB_KMS_KEY:-$DEFAULT_GKE_DB_KMS_KEY}"
  kms_location="$(derive_kms_location "$region")"
  local key_resource="projects/${project_id}/locations/${kms_location}/keyRings/${keyring}/cryptoKeys/${key}"
  print_info "Enabling CMEK database encryption on existing cluster '$cluster_name' (key: $key_resource)..."
  gcloud services enable cloudkms.googleapis.com --project="$project_id"
  local kr_err="" k_err=""
  kr_err="$(trap - ERR; retry_kms_create gcloud kms keyrings create "$keyring" --location="$kms_location" --project="$project_id")" || true
  if grep -Eq "$KMS_API_PROPAGATION_PATTERN" <<<"$kr_err"; then
    print_error "Cloud KMS keyring create failed after propagation retries: $kr_err"
    return 1
  fi
  k_err="$(trap - ERR; retry_kms_create gcloud kms keys create "$key" --keyring="$keyring" --location="$kms_location" \
    --purpose="encryption" --project="$project_id")" || true
  if grep -Eq "$KMS_API_PROPAGATION_PATTERN" <<<"$k_err"; then
    print_error "Cloud KMS key create failed after propagation retries: $k_err"
    return 1
  fi
  local project_number service_agent
  project_number=$(gcloud projects describe "$project_id" --format="value(projectNumber)")
  service_agent="service-${project_number}@container-engine-robot.iam.gserviceaccount.com"
  gcloud beta services identity create --service=container.googleapis.com --project="$project_id" 2>/dev/null || true
  retry_kms_create gcloud kms keys add-iam-policy-binding "$key" --keyring="$keyring" --location="$kms_location" \
    --member="serviceAccount:${service_agent}" \
    --role="roles/cloudkms.cryptoKeyEncrypterDecrypter" --project="$project_id" --quiet --format=none
  print_info "Updating the live cluster control plane; this can take several minutes..."
  gcloud container clusters update "$cluster_name" --location "$region" \
    --database-encryption-key="$key_resource" --project "$project_id" --quiet
}

# Determines the total node count of a GKE node pool to scale operation timeouts (#1286).
# Queries Managed Instance Group targetSize values when available (reflecting live
# autoscaled or resized counts), falling back to initialNodeCount * locations count.
get_node_pool_node_count() {
  local project_id="$1" cluster_name="$2" region="$3" pool_name="$4"
  local describe_out=""
  describe_out=$(trap - ERR; gcloud container node-pools describe "$pool_name" \
    --cluster="$cluster_name" --location="$region" --project="$project_id" \
    --format="value[separator='|'](initialNodeCount,locations.len(),instanceGroupUrls)" 2>/dev/null || true)
  [ -n "$describe_out" ] || { echo 0; return 0; }

  local init_count="" loc_count="" igm_urls=""
  IFS='|' read -r init_count loc_count igm_urls <<< "$describe_out" || true

  local total_igm_nodes=0
  local igm_expected=0
  local igm_succeeded=0
  if [ -n "$igm_urls" ]; then
    local url="" zone="" igm_name="" target_size=""
    local IFS=';'
    for url in $igm_urls; do
      if [[ "$url" =~ /zones/([^/]+)/instanceGroupManagers/([^/;]+) ]]; then
        igm_expected=$(( igm_expected + 1 ))
        zone="${BASH_REMATCH[1]}"
        igm_name="${BASH_REMATCH[2]}"
        target_size=$(trap - ERR; gcloud compute instance-groups managed describe "$igm_name" \
          --zone="$zone" --project="$project_id" --format="value(targetSize)" 2>/dev/null || true)
        if [[ "$target_size" =~ ^[0-9]+$ ]]; then
          total_igm_nodes=$(( total_igm_nodes + target_size ))
          igm_succeeded=$(( igm_succeeded + 1 ))
        fi
      fi
    done
  fi

  if [ "$igm_expected" -gt 0 ] && [ "$igm_succeeded" -eq "$igm_expected" ]; then
    echo "$total_igm_nodes"
    return 0
  fi

  if [[ "$init_count" =~ ^[0-9]+$ ]]; then
    if [[ ! "$loc_count" =~ ^[0-9]+$ ]] || [ "$loc_count" -lt 1 ]; then
      loc_count=1
    fi
    echo $(( init_count * loc_count ))
    return 0
  fi

  echo 0
}

# Computes the dynamic wait timeout (in seconds) for a node pool update (#1286):
# max(NODE_POOL_UPDATE_MIN_TIMEOUT_SECS, node_count * NODE_POOL_UPDATE_PER_NODE_TIMEOUT_SECS).
calculate_node_pool_update_timeout() {
  local node_count="${1:-0}"
  if [[ ! "$node_count" =~ ^[0-9]+$ ]]; then
    node_count=0
  fi
  local scaled=$(( node_count * NODE_POOL_UPDATE_PER_NODE_TIMEOUT_SECS ))
  if [ "$scaled" -gt "$NODE_POOL_UPDATE_MIN_TIMEOUT_SECS" ]; then
    echo "$scaled"
  else
    echo "$NODE_POOL_UPDATE_MIN_TIMEOUT_SECS"
  fi
}

# Polls a GKE long-running node pool operation until it reaches DONE (#1286),
# displaying progress while RUNNING/PENDING and extending the wait window up to
# NODE_POOL_UPDATE_MAX_TIMEOUT_SECS if the operation is still actively RUNNING
# when the estimated timeout is reached.
wait_for_gke_node_pool_operation() {
  local project_id="$1" region="$2" pool_name="$3" op_id="$4" timeout_secs="$5"
  local elapsed=0
  local consecutive_errors=0
  local max_timeout="$NODE_POOL_UPDATE_MAX_TIMEOUT_SECS"
  if [ "$timeout_secs" -gt "$max_timeout" ]; then
    max_timeout="$timeout_secs"
  fi

  print_info "Polling operation '${op_id}' for node pool '${pool_name}' (timeout: ${timeout_secs}s)..."

  while true; do
    local desc_out="" op_status="" op_detail="" op_status_msg="" op_error_msg=""
    if desc_out=$(trap - ERR; gcloud container operations describe "$op_id" \
        --location="$region" --project="$project_id" \
        --format="value[separator='|'](status,detail,statusMessage,error.message)" 2>/dev/null); then
      IFS='|' read -r op_status op_detail op_status_msg op_error_msg <<< "$desc_out" || true
      op_status="${op_status//[[:space:]]/}"
    fi

    if [ -z "$op_status" ]; then
      consecutive_errors=$(( consecutive_errors + 1 ))
      if [ "$consecutive_errors" -ge "$NODE_POOL_UPDATE_POLL_MAX_RETRIES" ]; then
        print_error "Failed to query status of GKE operation '${op_id}' after ${consecutive_errors} consecutive attempts."
        return 1
      fi
      print_warning "Transient error querying operation '${op_id}' (attempt ${consecutive_errors}/${NODE_POOL_UPDATE_POLL_MAX_RETRIES}); retrying..."
    else
      consecutive_errors=0
      if [ "$op_status" = "$GKE_OP_STATUS_DONE" ]; then
        local op_err="${op_error_msg:-$op_status_msg}"
        if [ -n "$op_err" ]; then
          print_error "GKE operation '${op_id}' for node pool '${pool_name}' finished with error: ${op_err}"
          return 1
        fi
        print_success "Node pool '${pool_name}' metadata migration completed (operation '${op_id}')."
        return 0
      fi

      local detail_suffix=""
      if [ -n "$op_detail" ]; then
        detail_suffix=" (${op_detail})"
      fi
      print_info "Node pool '${pool_name}' migration in progress: status=${op_status}${detail_suffix} (elapsed ${elapsed}s / ${timeout_secs}s)..."
    fi

    if [ "$elapsed" -ge "$timeout_secs" ]; then
      if [ "$op_status" = "$GKE_OP_STATUS_RUNNING" ] && [ "$elapsed" -lt "$max_timeout" ]; then
        timeout_secs=$(( timeout_secs + NODE_POOL_UPDATE_EXTENSION_SECS ))
        if [ "$timeout_secs" -gt "$max_timeout" ]; then
          timeout_secs="$max_timeout"
        fi
        print_warning "Operation '${op_id}' is still RUNNING after ${elapsed}s; extending wait timeout to ${timeout_secs}s..."
      else
        print_error "Timed out after ${elapsed}s waiting for GKE operation '${op_id}' on node pool '${pool_name}' (last status: ${op_status:-unknown})."
        return 1
      fi
    fi

    sleep "$NODE_POOL_UPDATE_POLL_INTERVAL_SECS"
    elapsed=$(( elapsed + NODE_POOL_UPDATE_POLL_INTERVAL_SECS ))
  done
}

# Migrates a legacy GCE_METADATA node pool to GKE_METADATA using async invocation
# and operation polling with dynamic node-scaled timeout (#1286).
migrate_node_pool_to_gke_metadata() {
  local project_id="$1" cluster_name="$2" region="$3" legacy_pool="$4"
  local node_count timeout_secs op_id
  node_count="$(get_node_pool_node_count "$project_id" "$cluster_name" "$region" "$legacy_pool")"
  timeout_secs="$(calculate_node_pool_update_timeout "$node_count")"
  print_warning "Node pool '${legacy_pool}' (${node_count} node(s)) uses the legacy GCE metadata server; migrating to GKE_METADATA (this recreates the pool's nodes; timeout: ${timeout_secs}s)..."

  if ! op_id=$(trap - ERR; gcloud container node-pools update "$legacy_pool" \
      --cluster="$cluster_name" --location="$region" --project="$project_id" \
      --workload-metadata=GKE_METADATA --async --format="value(name)" --quiet); then
    print_error "Failed to initiate metadata migration on node pool '${legacy_pool}'."
    return 1
  fi
  op_id="${op_id##*/}"
  op_id="${op_id//[[:space:]]/}"

  if [ -z "$op_id" ]; then
    op_id=$({ trap - ERR; gcloud container operations list \
      --location="$region" --project="$project_id" \
      --filter="targetLink ~ /clusters/${cluster_name}/nodePools/${legacy_pool}$ AND (status=RUNNING OR status=PENDING)" \
      --format="value(name)" 2>/dev/null || true; } | head -n1)
    op_id="${op_id##*/}"
    op_id="${op_id//[[:space:]]/}"
  fi

  if [ -n "$op_id" ]; then
    wait_for_gke_node_pool_operation "$project_id" "$region" "$legacy_pool" "$op_id" "$timeout_secs"
    return $?
  fi

  local live_mode=""
  live_mode=$(trap - ERR; gcloud container node-pools describe "$legacy_pool" \
    --cluster="$cluster_name" --location="$region" --project="$project_id" \
    --format="value(config.workloadMetadataConfig.mode)" 2>/dev/null || true)
  live_mode="${live_mode//[[:space:]]/}"
  if [ "$live_mode" = "GKE_METADATA" ]; then
    print_success "Node pool '${legacy_pool}' metadata migration completed."
    return 0
  fi

  print_error "Node pool '${legacy_pool}' metadata migration did not produce an operation ID and mode remains '${live_mode:-unknown}'."
  return 1
}

# Workload Identity on a pre-existing cluster is the other such behaviour:
# kube-agents requires the pool (every KSA→GSA binding rides it — without it
# the pods silently run as the node's service account), and the module's
# data source can only read it, so it is enabled here. No-op when the
# cluster does not exist yet:
# Terraform creates those with the pool on. The gke-cluster module's
# postcondition backstops installs driven through bare Terraform.
ensure_existing_cluster_workload_identity() {
  local project_id="$1" cluster_name="$2" region="$3"
  local pool is_autopilot

  is_autopilot=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="value(autopilot.enabled)" 2>/dev/null) || is_autopilot="false"
  if [ "$is_autopilot" = "True" ]; then
    print_success "Existing cluster '$cluster_name' is GKE Autopilot (Workload Identity enabled natively)."
    return 0
  fi

  # `trap - ERR` inside the substitution: bash 3.2 (macOS's default, the
  # curl|bash audience) runs the inherited ERR trap in the subshell even
  # though the outer failure is handled, printing a spurious abort banner
  # and writing a FAILED report mid-run.
  pool=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="value(workloadIdentityConfig.workloadPool)" 2>/dev/null) || return 0
  if [ "$pool" = "${project_id}.svc.id.goog" ]; then
    print_success "Existing cluster '$cluster_name' already has Workload Identity ($pool)."
  else
    print_info "Enabling the Workload Identity pool on existing cluster '$cluster_name'..."
    print_info "Updating the live cluster control plane; this can take several minutes..."
    gcloud container clusters update "$cluster_name" --location "$region" \
      --project "$project_id" --workload-pool="${project_id}.svc.id.goog" --quiet
  fi

  # Enabling the pool does not migrate node pools off the legacy GCE metadata
  # server, and pods on such pools still get the node's service account.
  # Standard-cluster concern: Autopilot pools are managed onto GKE_METADATA
  # already. Migrating a node pool recreates its nodes and restarts workloads,
  # so explicit opt-in is required.
  local legacy_pool
  local legacy_pools=()
  while IFS= read -r legacy_pool; do
    [ -n "$legacy_pool" ] || continue
    legacy_pools+=("$legacy_pool")
  done < <(trap - ERR; gcloud container node-pools list --cluster="$cluster_name" \
      --location="$region" --project="$project_id" \
      --format="csv[no-heading](name,config.workloadMetadataConfig.mode)" 2>/dev/null \
    | awk -F',' '$2 != "GKE_METADATA" {print $1}' || true)

  if [ "${#legacy_pools[@]}" -gt 0 ]; then
    if [ -z "${PARAM_MIGRATE_NODE_POOLS:-${MIGRATE_NODE_POOLS:-}}" ]; then
      if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
        PARAM_MIGRATE_NODE_POOLS="false"
      else
        local migrate_choice=""
        prompt_read "Node pool(s) '${legacy_pools[*]}' use the legacy GCE metadata server; migrating to GKE_METADATA recreates nodes and restarts workloads. Declining ends the install (kube-agents requires Workload Identity). Migrate now? (y/N)" migrate_choice "n"
        if is_truthy "$migrate_choice"; then
          PARAM_MIGRATE_NODE_POOLS="true"
        else
          PARAM_MIGRATE_NODE_POOLS="false"
        fi
      fi
    fi

    if ! is_truthy "${PARAM_MIGRATE_NODE_POOLS:-${MIGRATE_NODE_POOLS:-false}}"; then
      print_error "Existing cluster '$cluster_name' has node pool(s) '${legacy_pools[*]}' using the legacy GCE metadata server."
      print_info "kube-agents requires Workload Identity (GKE_METADATA) to authenticate agent and operator pods."
      print_info "Pods on these pools cannot use Workload Identity and would silently authenticate as the node's default compute service account."
      print_info "Migrating node pools recreates nodes and restarts workloads. Because explicit opt-in was not granted, provisioning cannot proceed."
      print_info "Aborting before making any cluster changes. Pass --migrate-node-pools or set MIGRATE_NODE_POOLS=true to authorize."
      return 1
    else
      for legacy_pool in "${legacy_pools[@]}"; do
        migrate_node_pool_to_gke_metadata "$project_id" "$cluster_name" "$region" "$legacy_pool"
      done
    fi
  fi
}

# What installing without NetworkPolicy enforcement costs, printed wherever the
# choice is offered or applied. Precise on purpose: the usual argument for
# accepting -- "we trust the workloads in this cluster" -- is about the
# operator's workloads, and the confinement at stake is ours. The shell
# sandbox is where model-authored commands run, and a NetworkPolicy is the
# only thing between it and the VPC. An operator who reads this and still
# says yes has made an informed decision, which is more than an abort-or-
# enable-Calico fork gives them.
print_no_network_policy_consequences() {
  local cluster_name="$1"
  print_warning "Installing onto '$cluster_name' WITHOUT NetworkPolicy enforcement. The cluster is not modified."
  print_info "Every NetworkPolicy this install ships is accepted by the API server and enforced by nothing:"
  print_info "  • the agent pod's ingress restriction and egress confinement (otherwise port 443 outside private ranges, and named in-cluster peers)"
  print_info "  • the shell sandbox's deny-all policy, which otherwise allows only cluster DNS and the credential proxy"
  print_info "  • the LiteLLM gateway, GitHub token minter, Hindsight and web console policies"
  print_info "What is lost is the confinement of kube-agents' own workloads, not of yours: the sandbox that runs model-authored commands can reach anything routable in this VPC. Trusting the workloads already in this cluster is a different decision."
  print_info "Recorded as ${NETWORK_POLICY_REPORT_FIELD}=${NP_ENFORCEMENT_ABSENT_ACCEPTED} in the install report and as the ${NETWORK_POLICY_ENFORCEMENT_ANNOTATION} annotation on the PlatformAgent. To confine it later, enable Dataplane V2 or the Calico addon on the cluster and re-run the installer."
}

# The interactive fork for an adopted cluster that enforces no NetworkPolicy.
# Three answers when the web console is off, and the default is the one that
# changes nothing: enable Calico (a control-plane update that may recreate
# nodes), install without enforcement (the cluster is untouched;
# print_no_network_policy_consequences says what that costs), or stop. When
# the web console is on (--enable-web-console / WEB_CONSOLE_ENABLED=true),
# installing without enforcement is not offered: the operator either enables
# Calico or stops (writing REFUSED_MISSING_NETWORK_POLICY before install.env
# is created). Sets the two PARAM_ variables; the caller acts on them. Never
# reached without a controlling TTY: an agent-driven run has to pass one of
# the applicable flags, and the skill tells it to ask first.
prompt_network_policy_choice() {
  local cluster_name="$1"
  local np_choice=""
  print_warning "Existing cluster '$cluster_name' enforces no NetworkPolicy (neither Dataplane V2 nor the legacy Calico addon)."
  if is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-false}}"; then
    print_info "The web console (--enable-web-console) requires NetworkPolicy enforcement, so installing without enforcement is not available on this run."
    print_info "  e) enable the legacy Calico addon and enforcement now: a control-plane update that may recreate node pools and restart workloads unrelated to kube-agents"
    print_info "  n) stop here, changing nothing"
    prompt_read "Choose (e/N)" np_choice "n"
    case "$np_choice" in
      [Ee])
        PARAM_ENABLE_NETWORK_POLICY="true"
        PARAM_ACCEPT_NO_NETWORK_POLICY="false"
        ;;
      *)
        print_info "Stopping without modifying the cluster or writing install.env."
        write_json_report "REFUSED_MISSING_NETWORK_POLICY"
        exit 1
        ;;
    esac
    return 0
  fi
  print_info "  e) enable the legacy Calico addon and enforcement now: a control-plane update that may recreate node pools and restart workloads unrelated to kube-agents"
  print_info "  a) install without NetworkPolicy enforcement: the cluster is not modified, and every policy kube-agents ships stays inert, including the ones confining the agent's shell sandbox"
  print_info "  n) stop here, changing nothing"
  prompt_read "Choose (e/a/N)" np_choice "n"
  case "$np_choice" in
    [Ee])
      PARAM_ENABLE_NETWORK_POLICY="true"
      PARAM_ACCEPT_NO_NETWORK_POLICY="false"
      ;;
    [Aa])
      PARAM_ENABLE_NETWORK_POLICY="false"
      PARAM_ACCEPT_NO_NETWORK_POLICY="true"
      ;;
    *)
      PARAM_ENABLE_NETWORK_POLICY="false"
      PARAM_ACCEPT_NO_NETWORK_POLICY="false"
      ;;
  esac
}

# NetworkPolicy enforcement on a pre-existing cluster is the third such
# behaviour: every NetworkPolicy this install ships — LiteLLM's, the
# minter's, Hindsight's, and the ones the operator generates around the
# agent — is accepted and silently inert on a cluster with neither Dataplane
# V2 nor the legacy Calico addon, which is GKE Standard's default shape.
# Clusters created by this repository's gke-cluster module have Dataplane V2;
# clusters created by other Terraform configurations or pre-existing Standard
# clusters may have neither Dataplane V2 nor Calico. Such a cluster has three
# outcomes when the web console is off, and the operator picks: enable the
# legacy Calico addon (--enable-network-policy, a control-plane update),
# install without enforcement (--accept-no-network-policy, the cluster
# untouched and the choice on record), or refuse. When the web console is on
# (--enable-web-console / WEB_CONSOLE_ENABLED=true), installing without
# enforcement is refused by the preflight and by the composition's
# precondition, leaving only Calico enablement or refusal. The gke-cluster
# module's postcondition backstops bare-Terraform installs, relaxed by the
# same variable when the console is off.
ensure_existing_cluster_network_policy() {
  local project_id="$1" cluster_name="$2" region="$3"
  local cluster_info
  # trap - ERR: same bash-3.2 subshell-trap suppression as the Workload
  # Identity probe above. Query status alongside network fields so an
  # unreadable cluster fails safely rather than attempting mutations.
  cluster_info=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="csv[no-heading](status,networkConfig.datapathProvider,networkPolicy.enabled)" 2>/dev/null || echo "")
  local status="" dp_provider="" legacy_np=""
  if [ -n "$cluster_info" ]; then
    IFS=',' read -r status dp_provider legacy_np <<< "$cluster_info" || true
  fi
  if [ -z "$status" ]; then
    print_error "Could not query NetworkPolicy configuration for existing cluster '$cluster_name'."
    print_info "Refusing to attempt cluster mutations on unread cluster state."
    return 1
  fi
  if [ "$dp_provider" = "ADVANCED_DATAPATH" ]; then
    print_success "Existing cluster '$cluster_name' runs Dataplane V2; NetworkPolicy enforcement is built in."
    NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ENFORCED"
    return 0
  fi
  if [ "$legacy_np" = "True" ] || [ "$legacy_np" = "true" ]; then
    print_success "Existing cluster '$cluster_name' already enforces NetworkPolicy (legacy Calico addon)."
    NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ENFORCED"
    return 0
  fi

  # No prompt here: by the time a run reaches this step the answer was given,
  # at prompt_existing_cluster_opt_ins or by a flag, and the preflight has
  # refused a run that has neither. The consequences were stated there too;
  # this step only says it is proceeding as accepted.
  if is_truthy "${PARAM_ACCEPT_NO_NETWORK_POLICY:-${ACCEPT_NO_NETWORK_POLICY:-false}}"; then
    print_warning "Installing onto '$cluster_name' WITHOUT NetworkPolicy enforcement, as accepted above. The cluster is not modified."
    NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ABSENT_ACCEPTED"
    return 0
  fi

  if ! is_truthy "${PARAM_ENABLE_NETWORK_POLICY:-${ENABLE_NETWORK_POLICY:-false}}"; then
    print_error "Existing cluster '$cluster_name' has neither Dataplane V2 nor legacy Calico NetworkPolicy."
    print_info "Enabling Calico may recreate nodes and restart workloads; installing without enforcement leaves the agent sandbox unconfined on the network. The cluster's owner decides which."
    if is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-false}}"; then
      print_info "The web console requires NetworkPolicy enforcement; pass --enable-network-policy (or disable the web console with --enable-web-console=false). Refusing to proceed."
    else
      print_info "Explicit opt-in was not provided (--enable-network-policy or --accept-no-network-policy). Refusing to proceed."
    fi
    return 1
  fi

  # Two calls, in this order. GKE rejects --enable-network-policy with "The
  # network policy addon must be enabled before updating the nodes" (HTTP 400)
  # until the Calico addon is on the control plane, and gcloud puts
  # --update-addons and --enable-network-policy in the same "exactly one of
  # these must be specified" argparse group, so they cannot be combined into a
  # single invocation.
  #
  # Unconditional, matching Google's documented procedure. Gating it on
  # addonsConfig.networkPolicyConfig.disabled looks tempting for the re-run
  # case — the guard above reads networkPolicy.enabled, so a re-run after the
  # enforcement call failed arrives here with the addon already on — but that
  # field cannot express it: GKE omits false booleans from addonsConfig, so
  # "off" prints True and "on" prints nothing, which is also what a failed
  # describe prints. A gate that skips on empty reintroduces the 400 the
  # moment describe fails. Re-enabling an already-enabled addon is a no-op.
  print_info "Enabling the NetworkPolicy addon on existing cluster '$cluster_name'..."
  gcloud container clusters update "$cluster_name" --location "$region" \
    --update-addons=NetworkPolicy=ENABLED --project "$project_id" --quiet
  print_info "Enabling NetworkPolicy enforcement on existing cluster '$cluster_name' (node pools may be recreated; this can take several minutes)..."
  gcloud container clusters update "$cluster_name" --location "$region" \
    --enable-network-policy --project "$project_id" --quiet
  local active_op
  active_op=$({ gcloud container operations list --location="$region" --project="$project_id" \
    --filter="targetLink ~ /clusters/${cluster_name}$ AND status=RUNNING" --format="value(name)" 2>/dev/null || true; } | head -n1)
  if [ -n "$active_op" ]; then
    print_info "Waiting for operation $active_op to complete..."
    gcloud container operations wait "$active_op" --location="$region" --project="$project_id" ||
      print_warning "Operation wait returned non-zero (it may have finished between list and wait); proceeding..."
  fi
  print_warning "Legacy Network Policy enabled. FQDN-based NetworkPolicies stay unsupported without Dataplane V2."
  NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ENABLED_BY_INSTALL"
}

# Interactively prompts for existing-cluster opt-in mutations before the Step 11 summary
prompt_existing_cluster_opt_ins() {
  local project_id="$1" cluster_name="$2" region="$3"
  [ "$PARAM_NON_INTERACTIVE" != "true" ] && [ "$PARAM_DRY_RUN" != "true" ] && has_controlling_tty || return 0

  local is_autopilot
  is_autopilot=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="value(autopilot.enabled)" 2>/dev/null || echo "false")
  [ "$is_autopilot" != "True" ] || return 0

  # Node pool migration opt-in prompt
  if [ -z "${PARAM_MIGRATE_NODE_POOLS:-${MIGRATE_NODE_POOLS:-}}" ]; then
    local legacy_pools=() legacy_pool
    while IFS= read -r legacy_pool; do
      [ -n "$legacy_pool" ] || continue
      legacy_pools+=("$legacy_pool")
    done < <(trap - ERR; gcloud container node-pools list --cluster="$cluster_name" \
        --location="$region" --project="$project_id" \
        --format="csv[no-heading](name,config.workloadMetadataConfig.mode)" 2>/dev/null \
      | awk -F',' '$2 != "GKE_METADATA" {print $1}' || true)

    if [ "${#legacy_pools[@]}" -gt 0 ]; then
      local migrate_choice=""
      prompt_read "Node pool(s) '${legacy_pools[*]}' use the legacy GCE metadata server; migrating to GKE_METADATA recreates nodes and restarts workloads. Declining ends the install (kube-agents requires Workload Identity). Migrate now? (y/N)" migrate_choice "n"
      if is_truthy "$migrate_choice"; then
        PARAM_MIGRATE_NODE_POOLS="true"
      else
        PARAM_MIGRATE_NODE_POOLS="false"
      fi
    fi
  fi

  # The NetworkPolicy fork: enable Calico, accept the absence, or stop
  if [ -z "${PARAM_ENABLE_NETWORK_POLICY:-${ENABLE_NETWORK_POLICY:-}}" ] && \
     [ -z "${PARAM_ACCEPT_NO_NETWORK_POLICY:-${ACCEPT_NO_NETWORK_POLICY:-}}" ]; then
    local cluster_info
    cluster_info=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
      --location="$region" --project="$project_id" \
      --format="csv[no-heading](status,networkConfig.datapathProvider,networkPolicy.enabled)" 2>/dev/null || echo "")
    local status="" dp_provider="" legacy_np=""
    if [ -n "$cluster_info" ]; then
      IFS=',' read -r status dp_provider legacy_np <<< "$cluster_info" || true
    fi
    if [ -n "$status" ] && [ "$dp_provider" != "ADVANCED_DATAPATH" ] && [ "$legacy_np" != "True" ] && [ "$legacy_np" != "true" ]; then
      prompt_network_policy_choice "$cluster_name"
    fi
  fi
}

# After the existing-cluster prompt and before install.env is written: carry
# an "install without NetworkPolicy enforcement" answer into the files.
#
# The answer arrives after the generator ran, and the generated tfvars must
# hold it -- the module's postcondition reads accept_no_network_policy, not
# the flag -- so regenerate from the same inputs plus the answer. The
# generator reuses the API_SERVER_KEY it exported on the first pass, so
# nothing new is minted. Then settle what install.env will record, which is
# the decision rather than the flag: the flag against a cluster that already
# enforces accepted nothing, and an unreadable cluster decides nothing (the
# preflight refuses it a few steps on). The preflight reaches the same answer
# and prints it; this only settles it before the bootstrap writes the file.
settle_network_policy_acceptance() {
  local project_id="$1" cluster_name="$2" region="$3" tfvars_file="$4" image_tag="$5"
  # When the web console is on, check_existing_cluster_network_policy_preflight
  # runs here (before bootstrap_install_env_file writes install.env) so a
  # refused non-interactive or no-TTY first install does not leave a stale
  # install.env with WEB_CONSOLE_ENABLED=true on disk, while an enforcing
  # cluster sets NETWORK_POLICY_ENFORCEMENT=enforced and proceeds.
  if is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-false}}"; then
    if [ "${PARAM_DRY_RUN:-false}" != "true" ]; then
      check_existing_cluster_network_policy_preflight "$1" "$2" "$3"
    fi
    return 0
  fi
  if is_truthy "${PARAM_ACCEPT_NO_NETWORK_POLICY:-false}" && ! is_truthy "${ACCEPT_NO_NETWORK_POLICY:-false}"; then
    export ACCEPT_NO_NETWORK_POLICY="true"
    KUBE_AGENTS_GENERATE_API_SERVER_KEY=true \
      KUBE_AGENTS_REQUIRE_SECRET_ANSWER=true \
      write_tfvars_from_state "$tfvars_file" "$image_tag"
  fi
  if is_truthy "${PARAM_ACCEPT_NO_NETWORK_POLICY:-${ACCEPT_NO_NETWORK_POLICY:-false}}"; then
    local np_probe=0
    is_existing_cluster_network_policy_satisfied "$project_id" "$cluster_name" "$region" || np_probe=$?
    if [ "$np_probe" -eq 1 ]; then
      NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ABSENT_ACCEPTED"
    fi
  fi
}

is_existing_cluster_node_pools_satisfied() {
  local project_id="$1" cluster_name="$2" region="$3"
  [ "${TFVARS_CREATE_CLUSTER:-true}" = "false" ] || return 0

  local is_autopilot
  is_autopilot=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="value(autopilot.enabled)" 2>/dev/null || echo "false")
  [ "$is_autopilot" != "True" ] || return 0

  local legacy_pools=() legacy_pool
  while IFS= read -r legacy_pool; do
    [ -n "$legacy_pool" ] || continue
    legacy_pools+=("$legacy_pool")
  done < <(trap - ERR; gcloud container node-pools list --cluster="$cluster_name" \
      --location="$region" --project="$project_id" \
      --format="csv[no-heading](name,config.workloadMetadataConfig.mode)" 2>/dev/null \
    | awk -F',' '$2 != "GKE_METADATA" {print $1}' || true)

  [ "${#legacy_pools[@]}" -eq 0 ] || return 1
  return 0
}

check_existing_cluster_node_pools_preflight() {
  local project_id="$1" cluster_name="$2" region="$3"
  [ "${TFVARS_CREATE_CLUSTER:-true}" = "false" ] || return 0

  local is_autopilot
  is_autopilot=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="value(autopilot.enabled)" 2>/dev/null || echo "false")
  [ "$is_autopilot" != "True" ] || return 0

  local legacy_pools=() legacy_pool
  while IFS= read -r legacy_pool; do
    [ -n "$legacy_pool" ] || continue
    legacy_pools+=("$legacy_pool")
  done < <(trap - ERR; gcloud container node-pools list --cluster="$cluster_name" \
      --location="$region" --project="$project_id" \
      --format="csv[no-heading](name,config.workloadMetadataConfig.mode)" 2>/dev/null \
    | awk -F',' '$2 != "GKE_METADATA" {print $1}' || true)

  [ "${#legacy_pools[@]}" -gt 0 ] || return 0

  if ! is_truthy "${PARAM_MIGRATE_NODE_POOLS:-${MIGRATE_NODE_POOLS:-false}}"; then
    print_error "Existing cluster '$cluster_name' has node pool(s) '${legacy_pools[*]}' using the legacy GCE metadata server."
    print_info "kube-agents requires Workload Identity (GKE_METADATA) to authenticate agent and operator pods."
    print_info "Pods on these pools cannot use Workload Identity and would silently authenticate as the node's default compute service account."
    print_info "Migrating node pools recreates nodes and restarts workloads. Because explicit opt-in was not granted, provisioning cannot proceed."
    print_info "Aborting before making any cluster changes. Pass --migrate-node-pools or set MIGRATE_NODE_POOLS=true to authorize."
    write_json_report "REFUSED_MISSING_NODE_POOL_MIGRATION"
    exit 1
  fi
}

check_existing_cluster_network_policy_preflight() {
  local project_id="$1" cluster_name="$2" region="$3"
  # A cluster this run creates comes up on Dataplane V2.
  if [ "${TFVARS_CREATE_CLUSTER:-true}" != "false" ]; then
    NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ENFORCED"
    return 0
  fi

  local np_status=0
  is_existing_cluster_network_policy_satisfied "$project_id" "$cluster_name" "$region" || np_status=$?
  if [ "$np_status" -eq 0 ]; then
    NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ENFORCED"
    return 0
  fi

  if [ "$np_status" -eq 2 ]; then
    print_error "Could not query NetworkPolicy configuration for existing cluster '$cluster_name'."
    print_info "Failed to read cluster details from GCP. Check cluster name, region, permissions, and network connectivity."
    write_json_report "FAILED_PREFLIGHT_CLUSTER_UNREADABLE"
    exit 1
  fi

  # The third answer: install anyway, on record, without touching the cluster.
  # The generated tfvars carry accept_no_network_policy = true, which is what
  # gets the plan past the module's postcondition. Refused when the web
  # console is on: the console holds the Platform Agent's API key with no login
  # of its own, and its deny-all-ingress NetworkPolicy is the only thing
  # keeping other pods in the cluster from reaching it.
  if is_truthy "${PARAM_ACCEPT_NO_NETWORK_POLICY:-${ACCEPT_NO_NETWORK_POLICY:-false}}"; then
    if is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-false}}"; then
      print_error "Existing cluster '$cluster_name' enforces no NetworkPolicy, and the web console (--enable-web-console / WEB_CONSOLE_ENABLED=true) requires NetworkPolicy enforcement."
      print_info "The web console holds the Platform Agent's API key with no login of its own; without NetworkPolicy enforcement, any pod in the cluster can reach it. Enable NetworkPolicy (--enable-network-policy, and remove ACCEPT_NO_NETWORK_POLICY=true from install.env) or disable the web console (--enable-web-console=false / WEB_CONSOLE_ENABLED=false)."
      write_json_report "REFUSED_WEB_CONSOLE_WITHOUT_NETWORK_POLICY"
      exit 1
    fi
    print_no_network_policy_consequences "$cluster_name"
    NETWORK_POLICY_ENFORCEMENT="$NP_ENFORCEMENT_ABSENT_ACCEPTED"
    # The settle step and this preflight each describe the cluster once. If
    # the first describe failed and this one succeeded, install.env was just
    # written without the key and nobody said so; the note reads the decision
    # and the file, so asking it again here closes that gap.
    note_unrecorded_network_policy_acceptance "$INSTALL_ENV_FILE"
    return 0
  fi

  if ! is_truthy "${PARAM_ENABLE_NETWORK_POLICY:-${ENABLE_NETWORK_POLICY:-false}}"; then
    print_error "Existing cluster '$cluster_name' enforces no NetworkPolicy (neither Dataplane V2 nor legacy Calico)."
    print_info "kube-agents ships NetworkPolicies that isolate the agent's execution sandbox; on this cluster they would be accepted and inert, and the Terraform apply refuses the plan."
    if is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-false}}"; then
      print_info "The web console (--enable-web-console / WEB_CONSOLE_ENABLED=true) requires NetworkPolicy enforcement, so --accept-no-network-policy cannot be used:"
      print_info "  --enable-network-policy (ENABLE_NETWORK_POLICY=true) enables the legacy Calico addon: a control-plane update that may recreate node pools and restart workloads unrelated to kube-agents."
      print_info "  Or pass --enable-web-console=false (WEB_CONSOLE_ENABLED=false) to disable the web console."
    else
      print_info "Two ways forward, and the cluster's owner chooses:"
      print_info "  --enable-network-policy (ENABLE_NETWORK_POLICY=true) enables the legacy Calico addon: a control-plane update that may recreate node pools and restart workloads unrelated to kube-agents."
      print_info "  --accept-no-network-policy (ACCEPT_NO_NETWORK_POLICY=true) installs without enforcement: the cluster is not modified, and the agent sandbox is unconfined on the network. Recorded in the report and on the PlatformAgent."
    fi
    print_info "Neither was given. Aborting before making any cluster changes."
    write_json_report "REFUSED_MISSING_NETWORK_POLICY"
    exit 1
  fi
}

# --model-max-tokens: a whole number of tokens, or empty for none. Refused here
# rather than left to Terraform's type check so the message names the flag; the
# tfvars generator checks again for the front doors that regenerate from
# install.env without this interview. Needs installer_common.sh sourced.
validate_model_max_tokens() {
  local value="${PARAM_MODEL_MAX_TOKENS:-${MODEL_MAX_TOKENS:-}}"
  if [ -n "$value" ] && ! is_non_negative_integer "$value"; then
    print_error "--model-max-tokens must be a whole number of tokens (0 or empty leaves the gateway default unset), got '${value}'."
    return 1
  fi
}

# --litellm-redaction-ip-action: refused here so the message names the flag.
# The tfvars generator checks again, while redaction is on, for upgrade.sh and
# the menu, which regenerate from install.env without this interview. Needs
# installer_common.sh sourced.
validate_litellm_redaction_ip_action() {
  local value="${PARAM_LITELLM_REDACTION_IP_ACTION:-$DEFAULT_LITELLM_REDACTION_IP_ACTION}"
  # Empty is unset, the chart's default: IP literals left alone (#8467).
  if [ -n "$value" ] && ! is_valid_redaction_ip_action "$value"; then
    print_error "--litellm-redaction-ip-action must be one of pseudonym, mask, off, got '${value}'."
    return 1
  fi
}

# The openai_compatible questions, shared by step 7 and the Day-2 menu: the
# model, the base URL, then the server pod's port or the CIDRs, whichever the
# URL needs, and the optional key and CA Secret. Each argument names the
# variable that holds an answer; its current value is the prompt's default.
# validate_openai_compatible_inputs judges the answers afterwards.
# The model name step 7 starts from. A model install.env pinned for another
# provider is not this server's, so on a switch to openai_compatible with no
# --model-default-name it starts empty and the check that follows stops the
# run instead of asking the server for the old provider's model. Only a
# recorded other provider counts: with none, a MODEL_DEFAULT_NAME given in the
# environment is this run's own answer.
# $1 the provider, $2 the model so far, $3 whether --model-default-name was
# typed, $4 the recorded MODEL_PROVIDER.
# The same holds for any other provider with no default model (a LiteLLM
# provider slug outside the table): the recorded model belongs to the old
# provider, and validate_model_provider_inputs then asks for one.
openai_compatible_model_for_run() {
  local provider="${1:-}" model="${2:-}" passed="${3:-false}" recorded="${4:-}"
  # Which providers have no default: openai_compatible always, and a slug
  # outside the table once installer_common.sh (sourced at step 2) can say so.
  local no_default=false
  if [ "$provider" = "openai_compatible" ]; then
    no_default=true
  elif declare -F is_table_model_provider >/dev/null && ! is_table_model_provider "$provider"; then
    no_default=true
  fi
  if [ "$no_default" = "true" ] && [ -n "$recorded" ] &&
    [ "$recorded" != "$provider" ] && [ "$passed" != "true" ]; then
    model=""
  fi
  printf '%s\n' "$model"
}

# The sixth provider entry: SAP AI Core or any other LiteLLM provider slug,
# with its credentials in a Secret the operator creates. Asks the slug, the
# model (prefilled with the slug's default when there is one, or with the
# model already pinned for that same slug) and the Secret's name. A typo is
# asked again only while someone can answer: without a controlling tty, or
# under --non-interactive, prompt_read answers with the default every time,
# so the function returns 1 instead of waiting for a better answer that
# cannot come, and the caller stops or goes back to its menu. $1..$3 the
# names of the caller's provider, model and Secret-name variables.
prompt_litellm_env_secret_provider() {
  local provider_var="$1" model_var="$2" secret_name_var="$3"
  local provider_was="${!provider_var}" model_was="${!model_var}" provider="" model=""
  local can_retry=true
  if [ "${PARAM_NON_INTERACTIVE:-false}" = "true" ] || ! has_controlling_tty; then
    can_retry=false
  fi
  # A table provider other than sap is not this entry's: start at sap.
  provider="$provider_was"
  if is_table_model_provider "$provider" && [ "$provider" != "sap" ]; then
    provider="sap"
  fi
  while :; do
    prompt_read "LiteLLM provider slug (sap, azure, bedrock, databricks, ...)" provider "$provider"
    if is_valid_model_provider "$provider" && { [ "$provider" = "sap" ] || ! is_table_model_provider "$provider"; }; then
      break
    fi
    # The other table providers have their own entries, with their own
    # credential prompts; accepting them here would skip those.
    if is_table_model_provider "$provider"; then
      print_error "'${provider}' has its own entry in the provider menu; this entry is for sap and any other LiteLLM provider slug."
    elif [ "$provider" = "chatgpt" ]; then
      print_error "'chatgpt' is not supported: a ChatGPT subscription needs an OAuth token store the chart does not ship. Use openai with an API key."
    else
      print_error "'${provider}' is not a LiteLLM provider slug (lowercase letters, digits and underscores)."
    fi
    [ "$can_retry" = "true" ] || return 1
  done
  model="$(default_model_for_provider "$provider")"
  if [ "$provider" = "$provider_was" ] && [ -n "$model_was" ]; then
    model="$model_was"
  fi
  while :; do
    prompt_read "Model name the provider serves" model "$model"
    [ -z "$model" ] || break
    print_error "A model name is required: the installer has no default for ${provider}."
    [ "$can_retry" = "true" ] || return 1
  done
  local secret_name="${!secret_name_var}"
  while :; do
    prompt_read "Secret in the agent's namespace holding the provider's credentials (you create it)" secret_name "$secret_name"
    validate_litellm_env_secret_name "$secret_name" && break
    [ "$can_retry" = "true" ] || return 1
  done
  printf -v "$provider_var" '%s' "$provider"
  printf -v "$model_var" '%s' "$model"
  printf -v "$secret_name_var" '%s' "$secret_name"
}

prompt_openai_compatible_settings() {
  local model_var="$1" api_base_var="$2" target_port_var="$3" egress_cidrs_var="$4"
  local api_key_var="$5" ca_name_var="$6" host_port="" host=""
  prompt_read "Model name the server serves (no default)" "$model_var" "${!model_var:-}"
  prompt_read "Server base URL including /v1 (e.g. http://<svc>.<namespace>.svc.cluster.local/v1)" "$api_base_var" "${!api_base_var:-}"
  if host_port="$(openai_compatible_url_host_port "${!api_base_var:-}")"; then
    host="${host_port% *}"
  fi
  # Each URL shape reads one of the two egress values and ignores the other.
  # Clear the one it does not ask for, so a value kept from an earlier URL
  # cannot fail validation behind a prompt that is never shown.
  if [ -n "$host" ] && [ -n "$(openai_compatible_service_namespace "$host")" ]; then
    printf -v "$egress_cidrs_var" '%s' ""
    prompt_read "Server pod port (the gateway's NetworkPolicy matches it, not the Service port)" "$target_port_var" "${!target_port_var:-}"
  elif [ -n "$host" ]; then
    printf -v "$target_port_var" '%s' ""
    prompt_read "Private ranges the server is reached at, comma-separated CIDRs (empty only for a public endpoint on 443; ${OPENAI_COMPATIBLE_CLEAR_ANSWER} clears a recorded value)" "$egress_cidrs_var" "${!egress_cidrs_var:-}"
  fi
  # The label keeps a recorded key off the screen.
  # No clear answer for the key: write_tfvars_from_state recovers an empty key
  # from the live Secret, so clearing it here would not stick. A key a server
  # no longer checks is harmless; remove it from the Secret to drop it.
  prompt_read "Server API key (optional)" "$api_key_var" "${!api_key_var:-}" true "${!api_key_var:+the current key}"
  prompt_read "Secret holding a CA, under ca.crt, that signs the server's certificate (optional; ${OPENAI_COMPATIBLE_CLEAR_ANSWER} clears a recorded name)" "$ca_name_var" "${!ca_name_var:-}"
  # prompt_read keeps a recorded value on an empty answer, so an endpoint that
  # no longer needs one of these optional values says so with the clear answer.
  local optional_var
  for optional_var in "$egress_cidrs_var" "$ca_name_var"; do
    if [ "${!optional_var:-}" = "$OPENAI_COMPATIBLE_CLEAR_ANSWER" ]; then
      printf -v "$optional_var" '%s' ""
    fi
  done
}

# Validates explicit values for existing-cluster opt-in flags (loud like --enable-gvisor)
validate_existing_cluster_opt_in_flags() {
  if { [ "${PARAM_MIGRATE_NODE_POOLS_PASSED:-false}" = "true" ] || [ -n "${PARAM_MIGRATE_NODE_POOLS:-}" ]; } && \
     [[ ! "$PARAM_MIGRATE_NODE_POOLS" =~ ^(true|false)$ ]]; then
    print_error "--migrate-node-pools must be either true or false."
    exit 1
  fi
  if { [ "${PARAM_ENABLE_NETWORK_POLICY_PASSED:-false}" = "true" ] || [ -n "${PARAM_ENABLE_NETWORK_POLICY:-}" ]; } && \
     [[ ! "$PARAM_ENABLE_NETWORK_POLICY" =~ ^(true|false)$ ]]; then
    print_error "--enable-network-policy must be either true or false."
    exit 1
  fi
  if { [ "${PARAM_ACCEPT_NO_NETWORK_POLICY_PASSED:-false}" = "true" ] || [ -n "${PARAM_ACCEPT_NO_NETWORK_POLICY:-}" ]; } && \
     [[ ! "$PARAM_ACCEPT_NO_NETWORK_POLICY" =~ ^(true|false)$ ]]; then
    print_error "--accept-no-network-policy must be either true or false."
    exit 1
  fi
  # Two answers to one question. A run carrying both would enable Calico and
  # then record that it did not, so it is refused before it reads the cluster
  # -- unless exactly one came from the command line, in which case the flag
  # beats the recorded value for this run, as install.env's contract says.
  # That is the documented "confine it later" path: an install that recorded
  # ACCEPT_NO_NETWORK_POLICY=true re-run with --enable-network-policy.
  if [ "${PARAM_ENABLE_NETWORK_POLICY:-}" = "true" ] && [ "${PARAM_ACCEPT_NO_NETWORK_POLICY:-}" = "true" ]; then
    if [ "${PARAM_ENABLE_NETWORK_POLICY_PASSED:-false}" = "true" ] && [ "${PARAM_ACCEPT_NO_NETWORK_POLICY_PASSED:-false}" != "true" ]; then
      print_info "--enable-network-policy overrides the ACCEPT_NO_NETWORK_POLICY=true your install configuration records, for this run. Remove that line once Calico is on, or every later upgrade waives the enforcement check."
      PARAM_ACCEPT_NO_NETWORK_POLICY="false"
      export ACCEPT_NO_NETWORK_POLICY="false"
    elif [ "${PARAM_ACCEPT_NO_NETWORK_POLICY_PASSED:-false}" = "true" ] && [ "${PARAM_ENABLE_NETWORK_POLICY_PASSED:-false}" != "true" ]; then
      print_info "--accept-no-network-policy overrides the ENABLE_NETWORK_POLICY=true your install configuration records, for this run."
      PARAM_ENABLE_NETWORK_POLICY="false"
      export ENABLE_NETWORK_POLICY="false"
    else
      print_error "--enable-network-policy and --accept-no-network-policy are two answers to one question; pass one (as flags, or as ENABLE_NETWORK_POLICY / ACCEPT_NO_NETWORK_POLICY in install.env)."
      print_info "The first enables the legacy Calico addon on the cluster (may recreate nodes); the second installs without NetworkPolicy enforcement and changes nothing."
      exit 1
    fi
  fi
  # Refuse up front only when --accept-no-network-policy was passed on the
  # command line. When ACCEPT_NO_NETWORK_POLICY=true was only inherited from
  # install.env, check_existing_cluster_network_policy_preflight probes the
  # live cluster first: if the cluster still enforces nothing it refuses with
  # REFUSED_WEB_CONSOLE_WITHOUT_NETWORK_POLICY, and if the cluster has since
  # enabled Dataplane V2 or Calico (the "confine it later" path) it proceeds
  # and note_stale_network_policy_acceptance tells the operator to remove the
  # stale line from install.env.
  if [ "${PARAM_ACCEPT_NO_NETWORK_POLICY_PASSED:-false}" = "true" ] && \
     is_truthy "${PARAM_ACCEPT_NO_NETWORK_POLICY:-false}" && \
     is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-false}}"; then
    print_error "--enable-web-console (WEB_CONSOLE_ENABLED=true) cannot be combined with --accept-no-network-policy (ACCEPT_NO_NETWORK_POLICY=true)."
    print_info "The web console holds the Platform Agent's API key with no login of its own, and its NetworkPolicy is what keeps other pods in the cluster from reaching it. Enable NetworkPolicy enforcement (--enable-network-policy or Dataplane V2, and remove any stale ACCEPT_NO_NETWORK_POLICY=true from install.env if the cluster already enforces it), or leave the web console off (--enable-web-console=false)."
    write_json_report "REFUSED_WEB_CONSOLE_WITHOUT_NETWORK_POLICY"
    exit 1
  fi
}

# ─── GitLab as the GitOps forge ───────────────────────────────────────────────
# The repository is a GitLab project path, the credential an access token the
# operator mounts into the credential broker from a Kubernetes Secret. The
# installer creates that Secret after the apply, from a prompt or a file, and
# never holds the token anywhere it persists: not install.env, not the tfvars,
# not the Terraform state, not argv, not an exported variable.

# The bare-hostname rule the operator and the broker apply to a forge host.
GITLAB_HOST_RE='^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$'

# GITOPS_REPO as the project's path: a URL on the forge's host, or a path,
# with a trailing .git or / dropped. Prints nothing for anything else. The
# segment grammar is the operator's (k8s-operator/api/v1alpha1/gitprovider.go):
# a letter, digit or underscore first, no dot last, and no .git or .atom
# ending, which GitLab reserves.
gitlab_repo_path() {
  local repo="$1" host="${2:-gitlab.com}"
  # Whitespace, a newline included, is in no segment the grammar admits; the
  # split below reads one line, so it is refused here, whole.
  [[ "$repo" =~ [[:space:]] ]] && return 0
  repo="${repo%/}"
  repo="${repo%.git}"
  case "$repo" in
    https://"$host"/*) repo="${repo#https://"$host"/}" ;;
    http://*|https://*|*://*|*@*:*) return 0 ;;
  esac
  local seg lower n=0 segs=()
  IFS=/ read -r -a segs <<<"$repo"
  [[ "$repo" == */ ]] && return 0
  # ${segs[@]+...}: `/` and `.git` leave no segment, and bash 3.2 treats an
  # empty array expansion as unbound under `set -u`.
  for seg in ${segs[@]+"${segs[@]}"}; do
    # The reserved endings in any case, as the operator compares them.
    lower="$(printf '%s' "$seg" | tr '[:upper:]' '[:lower:]')"
    if ! [[ "$seg" =~ ^[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?$ ]] || [[ "$lower" == *.git ]] || [[ "$lower" == *.atom ]]; then
      return 0
    fi
    n=$((n + 1))
  done
  [ "$n" -ge 2 ] && printf '%s' "$repo"
}

# Whether a path's first segment is a forge host rather than a group: GitLab's
# group grammar admits a dot, so `gitlab.com/acme/infra` would otherwise read
# as a group named gitlab.com. The broker lifts such a segment off as a host and
# refuses it, so the operator refuses it too; the installer says so first.
gitlab_path_starts_with_host() {
  local first="${1%%/*}" host="${2:-gitlab.com}"
  first="$(printf '%s' "$first" | tr '[:upper:]' '[:lower:]')"
  case "$first" in
    gitlab.com|www.gitlab.com|github.com|www.github.com|ssh.github.com|"$host") return 0 ;;
  esac
  return 1
}

# The broker reads no repository reference longer than this
# (gitprovider.go's BrokerMaxRepoRefLength).
GITLAB_MAX_REPO_URL_LENGTH=256

gitlab_repo_url() {
  printf 'https://%s/%s' "${GITOPS_HOST:-gitlab.com}" "${GITOPS_REPO:-}"
}

# Removes the pending forge switch from install.env FILE: the new forge's
# token steps succeeded, so the token Secret holds nothing of the old forge.
clear_gitops_pending_switch() {
  local file="$1"
  [ -f "$file" ] || return 0
  [ "${PARAM_DRY_RUN:-false}" = "true" ] && return 0
  grep -q -E "^[[:space:]]*(export[[:space:]]+)?GITOPS_SWITCH_FROM_(FORGE|SECRET)=" "$file" || return 0
  local tmp="${file}.tmp.$$"
  ( umask 077; : >"$tmp" )
  grep -E -v "^[[:space:]]*(export[[:space:]]+)?GITOPS_SWITCH_FROM_(FORGE|SECRET)=" "$file" >"$tmp" || true
  mv "$tmp" "$file"
  PARAM_GITOPS_PENDING_FROM_FORGE=""
  PARAM_GITOPS_PENDING_FROM_SECRET=""
}

# The GitLab and Bitbucket interviews: each asks, in a loop, for what the
# flags left out, until the validator accepts the answers. They read and set
# main's local github_repo (bash scopes locals dynamically), so a test can
# call one from a function that declares its own.
interview_gitlab_forge() {
  [[ "$github_repo" == */* ]] || github_repo=""
  while true; do
    prompt_read "GitLab host (gitlab.com, or your self-managed instance's hostname)" PARAM_GITOPS_HOST "${PARAM_GITOPS_HOST:-gitlab.com}"
    gitlab_host_is_self_managed "$PARAM_GITOPS_HOST" || PARAM_GITOPS_HOST=""
    # Answers given here are this run's choices, as the flags are: the
    # validator must not drop them as values install.env recorded.
    [ -n "$PARAM_GITOPS_HOST" ] && PARAM_GITOPS_HOST_FROM_FLAG="true"
    prompt_read "GitLab project path (group/project or group/subgroup/project)" github_repo "${github_repo}"
    [ -n "$github_repo" ] && PARAM_GITOPS_REPO_FROM_FLAG="true"
    local gl_secret_before="${PARAM_GITLAB_TOKEN_SECRET}"
    prompt_read "Kubernetes Secret to hold the GitLab token" PARAM_GITLAB_TOKEN_SECRET "${PARAM_GITLAB_TOKEN_SECRET}"
    # A name typed here is this run's choice, as --gitops-token-secret is.
    [ "$PARAM_GITLAB_TOKEN_SECRET" != "$gl_secret_before" ] && PARAM_GITLAB_TOKEN_SECRET_FROM_FLAG="true"
    # Only a self-managed instance can be behind a private CA.
    # No default: empty must stay a way to answer "none" on every pass.
    if gitlab_host_is_self_managed "${PARAM_GITOPS_HOST:-}" && [ -z "${PARAM_GITOPS_CA_SECRET:-}" ]; then
      prompt_read "PEM CA file that signed the instance's certificate (empty if a public CA signed it)" PARAM_GITOPS_CA_FILE ""
    fi
    PARAM_GITOPS_REPO="$github_repo"
    if [ -n "$github_repo" ] && validate_gitops_forge_flags && [ -n "${PARAM_GITOPS_REPO:-}" ]; then
      github_repo="$PARAM_GITOPS_REPO"
      break
    fi
    [ -z "$github_repo" ] && print_error "A GitLab install needs the project's full path."
    # With no terminal every answer is the same default, so asking again
    # would spin.
    has_controlling_tty || exit 1
  done
  print_info "The token is asked for after the cluster is up, and goes straight into Secret '${PARAM_GITLAB_TOKEN_SECRET}'."
  print_info "It needs the api and write_repository scopes, with Developer access to the project."
}

interview_bitbucket_forge() {
  local bb_label
  bb_label="$(gitops_forge_label "$PARAM_GITOPS_FORGE")"
  [[ "$github_repo" == */* ]] || github_repo=""
  while true; do
    if [ "$PARAM_GITOPS_FORGE" = "bitbucket-datacenter" ]; then
      prompt_read "Bitbucket Data Center hostname (served at the root path on port 443)" PARAM_GITOPS_HOST "${PARAM_GITOPS_HOST:-}"
      # Answers given here are this run's choices, as the flags are: the
      # validator must not drop them as values install.env recorded.
      [ -n "$PARAM_GITOPS_HOST" ] && PARAM_GITOPS_HOST_FROM_FLAG="true"
      prompt_read "Repository path (PROJECTKEY/repo-slug)" github_repo "${github_repo}"
    else
      prompt_read "Repository path (workspace/repo-slug)" github_repo "${github_repo}"
    fi
    local secret_before="${PARAM_GITLAB_TOKEN_SECRET}"
    [ -n "$github_repo" ] && PARAM_GITOPS_REPO_FROM_FLAG="true"
    prompt_read "Kubernetes Secret to hold the ${bb_label} token" PARAM_GITLAB_TOKEN_SECRET "${PARAM_GITLAB_TOKEN_SECRET}"
    # A name typed here is this run's choice, as --gitops-token-secret is.
    [ "$PARAM_GITLAB_TOKEN_SECRET" != "$secret_before" ] && PARAM_GITLAB_TOKEN_SECRET_FROM_FLAG="true"
    if [ "$PARAM_GITOPS_FORGE" = "bitbucket-datacenter" ] && [ -z "${PARAM_GITOPS_CA_SECRET:-}" ]; then
      prompt_read "PEM CA file that signed the instance's certificate (empty if a public CA signed it)" PARAM_GITOPS_CA_FILE ""
    fi
    PARAM_GITOPS_REPO="$github_repo"
    if [ "$PARAM_GITOPS_FORGE" = "bitbucket-datacenter" ] && [ -z "${PARAM_GITOPS_HOST:-}" ]; then
      print_error "A Bitbucket Data Center install needs the instance's hostname."
    elif [ -n "$github_repo" ] && validate_gitops_forge_flags && [ -n "${PARAM_GITOPS_REPO:-}" ]; then
      github_repo="$PARAM_GITOPS_REPO"
      break
    fi
    [ -z "$github_repo" ] && print_error "A ${bb_label} install needs the repository's path."
    has_controlling_tty || exit 1
  done
  print_info "The token is asked for after the cluster is up, and goes straight into Secret '${PARAM_GITLAB_TOKEN_SECRET}'."
}

# True for a forge whose credential is an access token the administrator puts
# in a Kubernetes Secret: every forge but github, which uses the GitHub App.
gitops_forge_uses_token() {
  case "${1:-github}" in
    gitlab|bitbucket|bitbucket-datacenter) return 0 ;;
  esac
  return 1
}

# The forge's name for a reader.
gitops_forge_label() {
  case "${1:-github}" in
    gitlab) printf 'GitLab' ;;
    bitbucket) printf 'Bitbucket Cloud' ;;
    bitbucket-datacenter) printf 'Bitbucket Data Center' ;;
    *) printf 'GitHub' ;;
  esac
}

# The default name of the forge's token Secret, and of its CA Secret.
default_gitops_token_secret() {
  case "${1:-github}" in
    bitbucket|bitbucket-datacenter) printf '%s' "${DEFAULT_BITBUCKET_TOKEN_SECRET:-bitbucket-forge-token}" ;;
    *) printf '%s' "${DEFAULT_GITLAB_TOKEN_SECRET:-gitlab-forge-token}" ;;
  esac
}

default_gitops_ca_secret() {
  case "${1:-github}" in
    bitbucket-datacenter) printf '%s' "${DEFAULT_BITBUCKET_CA_SECRET:-bitbucket-forge-ca}" ;;
    *) printf '%s' "${DEFAULT_GITOPS_CA_SECRET:-gitlab-forge-ca}" ;;
  esac
}

# The web page of the GitOps repository on a forge with a token.
gitops_repo_url() {
  local repo="${GITOPS_REPO:-}"
  case "${GITOPS_FORGE:-github}" in
    bitbucket) printf 'https://bitbucket.org/%s' "$repo" ;;
    bitbucket-datacenter) printf 'https://%s/projects/%s/repos/%s' "${GITOPS_HOST:-}" "${repo%%/*}" "${repo#*/}" ;;
    *) gitlab_repo_url ;;
  esac
}

# The repository path a Bitbucket forge accepts, printed, or nothing for a
# value it refuses. Cloud: `workspace/slug`, or its https URL on
# bitbucket.org. Data Center: `KEY/slug`, or its clone URL
# (`https://HOST/scm/KEY/slug.git`) or web URL
# (`https://HOST/projects/KEY/repos/slug`). A personal Data Center repository
# (`~user/slug`) is not served in this release. The grammars mirror the
# operator's bitbucketWorkspaceRegex and bitbucketProjectKeyRegex.
bitbucket_repo_path() {
  local forge="$1" repo="$2" host="${3:-}"
  [[ "$repo" =~ [[:space:]] ]] && return 0
  repo="${repo%/}"
  # The clone dialog's URL names the user who copied it
  # (https://alice@bitbucket.org/...). The user is not part of the path.
  if [[ "$repo" =~ ^https://[^/@]+@ ]]; then
    repo="https://${repo#https://*@}"
  fi
  if [ "$forge" = "bitbucket" ]; then
    case "$repo" in
      https://bitbucket.org/*|https://www.bitbucket.org/*) repo="${repo#https://}"; repo="${repo#*/}" ;;
      *://*|*@*:*) return 0 ;;
    esac
  else
    case "$repo" in
      https://"$host"/scm/*) repo="${repo#https://"$host"/scm/}" ;;
      https://"$host"/projects/*/repos/*)
        repo="${repo#https://"$host"/projects/}"
        repo="${repo%%/repos/*}/${repo#*/repos/}"
        repo="${repo%%/browse*}"
        ;;
      *://*|*@*:*) return 0 ;;
    esac
  fi
  repo="${repo%.git}"
  local owner="${repo%%/*}" slug="${repo#*/}"
  [ "$owner" != "$repo" ] || return 0
  [[ "$slug" == */* ]] && return 0
  [[ "$slug" =~ ^[A-Za-z0-9_.-]+$ ]] || return 0
  case "$slug" in .|..) return 0 ;; esac
  if [ "$forge" = "bitbucket" ]; then
    [[ "$owner" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || return 0
  else
    [[ "$owner" =~ ^[A-Za-z][A-Za-z0-9_]*$ ]] || return 0
  fi
  printf '%s' "${owner}/${slug}"
}

# The domains where Atlassian runs Bitbucket Cloud and its own services, which
# are never a Bitbucket Data Center (the bitbucket provider's ReservedDomains).
BITBUCKET_RESERVED_HOST_RE='(^|\.)(bitbucket\.org|bitbucket\.io|atlassian\.com|atlassian\.net)$'
BITBUCKET_UUID_RE='^(\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})$'

# Checks the Bitbucket inputs (Cloud or Data Center): the host, the
# repository, the identity, the token sources and the CA. Called by
# validate_gitops_forge_flags after the forge switch is settled.
validate_bitbucket_forge_flags() {
  local forge="$1" label
  label="$(gitops_forge_label "$forge")"
  if [ "$forge" = "bitbucket" ]; then
    case "${PARAM_GITOPS_HOST:-}" in
      ""|bitbucket.org|www.bitbucket.org) PARAM_GITOPS_HOST="" ;;
      *)
        print_error "--gitops-forge=bitbucket is Bitbucket Cloud, at bitbucket.org only (got --gitops-host '${PARAM_GITOPS_HOST}'). For a Bitbucket Data Center instance, pass --gitops-forge=bitbucket-datacenter."
        return 1
        ;;
    esac
    if [ -n "${PARAM_GITOPS_CA_FILE:-}" ] || [ -n "${PARAM_GITOPS_CA_SECRET:-}" ]; then
      if [ "${PARAM_GITOPS_CA_FILE_FROM_FLAG:-false}" = "true" ]; then
        print_error "--gitops-ca-file is for a self-managed instance. bitbucket.org uses the public CAs."
        return 1
      fi
      PARAM_GITOPS_CA_FILE=""
      PARAM_GITOPS_CA_SECRET=""
    fi
  else
    local host="${PARAM_GITOPS_HOST:-}"
    # A clone or page URL in --gitops-repo names the instance: with no host
    # given, it is taken from there, and held to the host rules below.
    if [ -z "$host" ] && [[ "${PARAM_GITOPS_REPO:-}" =~ ^https://([^/@]+@)?([^/]+)/ ]]; then
      host="${BASH_REMATCH[2]}"
      PARAM_GITOPS_HOST="$host"
      print_info "Taking the Bitbucket Data Center host '${host}' from --gitops-repo."
    fi
    # An interactive run asks for the host in the interview, which comes
    # after this check; only a run that cannot ask needs the flag here.
    if [ -z "$host" ] && { [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; }; then
      print_error "--gitops-forge=bitbucket-datacenter needs --gitops-host: the instance's hostname."
      return 1
    fi
    if [ -n "$host" ]; then
    # D9: the broker builds the instance's URLs from the hostname alone, so an
    # instance under a context path (https://host/bitbucket) or on another
    # port is not served in this release.
    if [[ "$host" == */* ]] || [[ "$host" == *:* ]]; then
      print_error "--gitops-host must be the hostname alone (got '${host}'). Bitbucket Data Center must serve at the root path on port 443: a context path or a port is not supported in this release. Put a reverse proxy in front of the instance if it serves elsewhere."
      return 1
    fi
    if ! [[ "$host" =~ $GITLAB_HOST_RE ]] || [ "${#host}" -gt 253 ]; then
      print_error "--gitops-host must be a bare lowercase hostname (got '${host}')."
      return 1
    fi
    if [[ "$host" =~ $BITBUCKET_RESERVED_HOST_RE ]] || [[ "$host" =~ $GITHUB_RESERVED_HOST_RE ]] || [[ "$host" =~ (^|\.)gitlab\.com$ ]]; then
      print_error "'${host}' is a hosted service's domain, not a Bitbucket Data Center instance. For Bitbucket Cloud, pass --gitops-forge=bitbucket."
      return 1
    fi
    fi
  fi
  if [ -n "${PARAM_GITHUB_APP_ID:-}" ] || [ -n "${PARAM_GITHUB_PEM_PATH:-}" ]; then
    if [ "${PARAM_GITHUB_APP_FROM_FLAG:-false}" = "true" ]; then
      print_error "--github-app-id and --github-pem-path configure the GitHub token minter, which a ${label} install does not have."
      return 1
    fi
    print_info "Dropping the recorded GitHub App (GITHUB_APP_ID, GITHUB_PEM_PATH): a ${label} install has no token minter."
    PARAM_GITHUB_APP_ID=""
    PARAM_GITHUB_PEM_PATH=""
  fi
  if [ "$forge" = "bitbucket-datacenter" ] && [ -z "${PARAM_GITOPS_HOST:-}" ]; then
    # An interactive run with no host yet: the interview asks for the host
    # and validates again, so the repository is parsed then.
    :
  elif [ -n "${PARAM_GITOPS_REPO:-}" ]; then
    local path
    path="$(bitbucket_repo_path "$forge" "$PARAM_GITOPS_REPO" "${PARAM_GITOPS_HOST:-}")"
    if [ -z "$path" ]; then
      if [ "$forge" = "bitbucket" ]; then
        print_error "--gitops-repo must be workspace/repo-slug (a lowercase workspace ID), or the repository's https URL on bitbucket.org (got '${PARAM_GITOPS_REPO}')."
      else
        print_error "--gitops-repo must be PROJECTKEY/repo-slug, or the repository's https URL on ${PARAM_GITOPS_HOST} (got '${PARAM_GITOPS_REPO}'). A personal repository (~user/slug) is not supported."
      fi
      return 1
    fi
    local url="https://${PARAM_GITOPS_HOST:-bitbucket.org}/${path}"
    if [ "${#url}" -gt "$GITLAB_MAX_REPO_URL_LENGTH" ]; then
      print_error "The GitOps repository's URL is ${#url} characters; the credential broker reads at most ${GITLAB_MAX_REPO_URL_LENGTH}."
      return 1
    fi
    PARAM_GITOPS_REPO="$path"
  elif [ "$PARAM_NON_INTERACTIVE" = "true" ]; then
    print_error "A ${label} install needs --gitops-repo: the repository's path ($([ "$forge" = "bitbucket" ] && echo workspace/repo-slug || echo PROJECTKEY/repo-slug))."
    return 1
  fi
  if [ -n "${PARAM_GITOPS_IDENTITY:-}" ] && [ "$forge" = "bitbucket" ] && ! [[ "$PARAM_GITOPS_IDENTITY" =~ $BITBUCKET_UUID_RE ]]; then
    print_error "--gitops-identity on Bitbucket Cloud is the account UUID the access token acts as, with or without braces (got '${PARAM_GITOPS_IDENTITY}')."
    return 1
  fi
  # The CRD's grammar for identity, on both providers: a value outside it
  # would pass here and fail at the apply, after the cluster work.
  if [ -n "${PARAM_GITOPS_IDENTITY:-}" ] && ! [[ "$PARAM_GITOPS_IDENTITY" =~ ^[A-Za-z0-9._@+{}-]{1,255}$ ]]; then
    print_error "--gitops-identity must be 1 to 255 letters, digits and . _ @ + { } - (got '${PARAM_GITOPS_IDENTITY}')."
    return 1
  fi
  validate_gitops_token_inputs || return 1
  if [ "$forge" = "bitbucket-datacenter" ]; then
    validate_gitops_ca_inputs "$(default_gitops_ca_secret "$forge")"
  fi
}

# Checks the forge inputs: the GitLab ones, the GitHub Enterprise Server ones,
# and that each forge was given none of the other's.
validate_gitops_forge_flags() {
  case "${PARAM_GITOPS_FORGE:-github}" in
    github|gitlab|bitbucket|bitbucket-datacenter) ;;
    *)
      print_error "--gitops-forge must be github, gitlab, bitbucket or bitbucket-datacenter (got '${PARAM_GITOPS_FORGE}')."
      return 1
      ;;
  esac
  local forge="${PARAM_GITOPS_FORGE:-github}"
  # A host and a CA Secret that install.env recorded for the other forge are
  # that install's, not this run's: a switch of forge drops them. A host given
  # by flag is this run's and is judged below.
  # Only a forge the file names: a file with no GITOPS_FORGE records no host,
  # and a host the interview just asked for is this run's.
  local recorded_forge="${PARAM_GITOPS_RECORDED_FORGE:-}"
  if [ -n "$recorded_forge" ] && [ "$recorded_forge" != "$forge" ]; then
    local recorded_label forge_label
    recorded_label="$(gitops_forge_label "$recorded_forge")"
    [ "$recorded_forge" = "github" ] && recorded_label="GitHub Enterprise Server"
    forge_label="$(gitops_forge_label "$forge")"
    if [ -n "${PARAM_GITOPS_HOST:-}" ] && [ "${PARAM_GITOPS_HOST_FROM_FLAG:-false}" != "true" ] &&
      [ "$PARAM_GITOPS_HOST" = "${PARAM_GITOPS_RECORDED_HOST:-}" ]; then
      print_info "Dropping the recorded ${recorded_label} host '${PARAM_GITOPS_HOST}': this run's GitOps forge is ${forge_label}."
      PARAM_GITOPS_HOST=""
    fi
    # Only the CA Secret install.env recorded: one that this run's CA file
    # named (validate_gitops_ca_inputs, on an earlier call) is the new forge's.
    if [ -n "${PARAM_GITOPS_CA_SECRET:-}" ] && [ "$PARAM_GITOPS_CA_SECRET" = "${PARAM_GITOPS_RECORDED_CA_SECRET:-}" ]; then
      print_info "Dropping the recorded ${recorded_label} CA Secret '${PARAM_GITOPS_CA_SECRET}': this run's GitOps forge is ${forge_label}."
      PARAM_GITOPS_CA_SECRET=""
    fi
    # The identity and the default Secret name are the recorded forge's too.
    if [ -n "${PARAM_GITOPS_IDENTITY:-}" ] && [ "${PARAM_GITOPS_IDENTITY_FROM_FLAG:-false}" != "true" ] &&
      [ "$PARAM_GITOPS_IDENTITY" = "${PARAM_GITOPS_RECORDED_IDENTITY:-}" ]; then
      print_info "Dropping the recorded ${recorded_label} identity '${PARAM_GITOPS_IDENTITY}': this run's GitOps forge is ${forge_label}."
      PARAM_GITOPS_IDENTITY=""
    fi
    # The repository install.env recorded is the old forge's: the three
    # grammars (group/project, workspace/slug, KEY/slug) often fit each other,
    # so it would pass the new forge's check and name the wrong repository.
    if gitops_forge_uses_token "$forge" && [ "${PARAM_GITOPS_REPO_FROM_FLAG:-false}" != "true" ] &&
      [ -n "${PARAM_GITOPS_REPO:-}" ] && [ "$PARAM_GITOPS_REPO" = "${PARAM_GITOPS_RECORDED_REPO:-}" ]; then
      print_info "Dropping the recorded ${recorded_label} repository '${PARAM_GITOPS_REPO}': this run's GitOps forge is ${forge_label}."
      PARAM_GITOPS_REPO=""
    fi
  fi
  # A switch between two forges with a token: a live one, or one an earlier
  # run left pending (it recorded the new forge and stopped before the token
  # steps). The old forge's Secret is the one install.env recorded, never a
  # name this run or its interview chose.
  local switch_from="" old_secret=""
  if [ -n "$recorded_forge" ] && [ "$recorded_forge" != "$forge" ]; then
    switch_from="$recorded_forge"
    old_secret="${PARAM_GITOPS_RECORDED_TOKEN_SECRET:-$(default_gitops_token_secret "$recorded_forge")}"
  elif [ -n "${PARAM_GITOPS_PENDING_FROM_FORGE:-}" ] && [ "$PARAM_GITOPS_PENDING_FROM_FORGE" != "$forge" ]; then
    switch_from="$PARAM_GITOPS_PENDING_FROM_FORGE"
    old_secret="${PARAM_GITOPS_PENDING_FROM_SECRET:-$(default_gitops_token_secret "$switch_from")}"
  fi
  PARAM_GITOPS_SWITCH_FROM=""
  PARAM_GITOPS_OLD_TOKEN_SECRET=""
  PARAM_GITOPS_TOKEN_MUST_REPLACE="false"
  if [ -n "$switch_from" ] && gitops_forge_uses_token "$switch_from" && gitops_forge_uses_token "$forge"; then
    local from_label to_label
    from_label="$(gitops_forge_label "$switch_from")"
    to_label="$(gitops_forge_label "$forge")"
    PARAM_GITOPS_SWITCH_FROM="$switch_from"
    PARAM_GITOPS_OLD_TOKEN_SECRET="$old_secret"
    # The old Secret holds the other forge's token, whatever its name:
    # bitbucket and bitbucket-datacenter share the default name, and a custom
    # name carries over too. Kept, the broker would send one forge's token to
    # the other's host. So it is kept only when this run names the new token
    # or the Secret that holds it.
    if [ -z "${PARAM_GITLAB_TOKEN_FILE:-}" ] && [ "${PARAM_GITLAB_TOKEN_SECRET_FROM_FLAG:-false}" != "true" ]; then
      # No terminal is the same as --non-interactive here: the token prompt
      # after the apply cannot run, and the old token would stay.
      if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
        print_error "The token Secret '${old_secret}' holds the ${from_label} token, and this run's GitOps forge is ${to_label}. Give the ${to_label} token with --gitops-token-file, or name the Secret that holds it with --gitops-token-secret."
        return 1
      fi
      PARAM_GITOPS_TOKEN_MUST_REPLACE="true"
    fi
    if [ "${PARAM_GITLAB_TOKEN_SECRET_FROM_FLAG:-false}" != "true" ] &&
      [ "${PARAM_GITLAB_TOKEN_SECRET:-}" = "$(default_gitops_token_secret "$switch_from")" ]; then
      PARAM_GITLAB_TOKEN_SECRET="$(default_gitops_token_secret "$forge")"
    fi
  fi
  # Only a Bitbucket forge reads an identity.
  case "$forge" in
    bitbucket|bitbucket-datacenter) ;;
    *)
      if [ -n "${PARAM_GITOPS_IDENTITY:-}" ]; then
        print_error "--gitops-identity applies only with --gitops-forge=bitbucket or bitbucket-datacenter."
        return 1
      fi
      ;;
  esac
  case "$forge" in
    bitbucket|bitbucket-datacenter)
      validate_bitbucket_forge_flags "$forge"
      return
      ;;
    gitlab) ;;
    *)
      validate_github_forge_flags
      return
      ;;
  esac
  if [ -n "${PARAM_GITOPS_HOST:-}" ]; then
    if ! [[ "$PARAM_GITOPS_HOST" =~ $GITLAB_HOST_RE ]]; then
      print_error "--gitops-host must be a bare lowercase hostname, with no scheme, path or port (got '${PARAM_GITOPS_HOST}')."
      return 1
    fi
    # Every domain where GitHub runs its own services, as the operator's
    # gitlab provider refuses them (the github provider's ReservedDomains).
    if [[ "$PARAM_GITOPS_HOST" =~ $GITHUB_RESERVED_HOST_RE ]]; then
      print_error "'${PARAM_GITOPS_HOST}' is a GitHub host, not a GitLab one."
      return 1
    fi
    # And every domain where Atlassian runs Bitbucket Cloud and its own
    # services (the bitbucket provider's ReservedDomains).
    if [[ "$PARAM_GITOPS_HOST" =~ $BITBUCKET_RESERVED_HOST_RE ]]; then
      print_error "'${PARAM_GITOPS_HOST}' is a Bitbucket or Atlassian host, not a GitLab one. For Bitbucket Cloud, pass --gitops-forge=bitbucket."
      return 1
    fi
  fi
  if [ -n "${PARAM_GITHUB_APP_ID:-}" ] || [ -n "${PARAM_GITHUB_PEM_PATH:-}" ]; then
    if [ "${PARAM_GITHUB_APP_FROM_FLAG:-false}" = "true" ]; then
      print_error "--github-app-id and --github-pem-path configure the GitHub token minter, which a GitLab install does not have."
      return 1
    fi
    # Recorded by a GitHub install this run switches to GitLab: the minter
    # goes with the forge, and install.env stops recording it once the
    # switch is applied.
    print_info "Dropping the recorded GitHub App (GITHUB_APP_ID, GITHUB_PEM_PATH): a GitLab install has no token minter."
    PARAM_GITHUB_APP_ID=""
    PARAM_GITHUB_PEM_PATH=""
  fi
  if [ -n "${PARAM_GITOPS_REPO:-}" ]; then
    local path
    path="$(gitlab_repo_path "$PARAM_GITOPS_REPO" "${PARAM_GITOPS_HOST:-gitlab.com}")"
    if [ -n "$path" ] && gitlab_path_starts_with_host "$path" "${PARAM_GITOPS_HOST:-gitlab.com}"; then
      print_error "--gitops-repo '${PARAM_GITOPS_REPO}' starts with a host. Give the project path alone (group/project), and the host with --gitops-host."
      return 1
    fi
    local url="https://${PARAM_GITOPS_HOST:-gitlab.com}/${path}"
    if [ -n "$path" ] && [ "${#url}" -gt "$GITLAB_MAX_REPO_URL_LENGTH" ]; then
      print_error "The GitOps project's URL is ${#url} characters; the credential broker reads at most ${GITLAB_MAX_REPO_URL_LENGTH}."
      return 1
    fi
    if [ -z "$path" ]; then
      print_error "--gitops-repo must be the GitLab project's full path, group/project or group/subgroup/project, or its https URL on ${PARAM_GITOPS_HOST:-gitlab.com} (got '${PARAM_GITOPS_REPO}')."
      return 1
    fi
    PARAM_GITOPS_REPO="$path"
  elif [ "$PARAM_NON_INTERACTIVE" = "true" ]; then
    print_error "A GitLab install needs --gitops-repo: the project's full path (group/project)."
    return 1
  fi
  validate_gitops_token_inputs || return 1
  # A private CA is for a self-managed host only: gitlab.com presents a
  # certificate the public CAs sign, and a private CA must never vouch for it.
  if ! gitlab_host_is_self_managed "${PARAM_GITOPS_HOST:-}"; then
    if [ -n "${PARAM_GITOPS_CA_FILE:-}" ] && [ "${PARAM_GITOPS_CA_FILE_FROM_FLAG:-false}" != "true" ]; then
      # An interview answer for an earlier host: the user went back and chose
      # gitlab.com, so the file is not theirs to keep. Refusing it would
      # repeat on every pass, with no prompt left to clear it.
      print_info "Dropping the CA file from the earlier answer: gitlab.com uses the public CAs."
      PARAM_GITOPS_CA_FILE=""
    fi
    if [ -n "${PARAM_GITOPS_CA_FILE:-}" ]; then
      print_error "--gitops-ca-file is for a self-managed GitLab: give its hostname with --gitops-host. gitlab.com uses the public CAs."
      return 1
    fi
    if [ -n "${PARAM_GITOPS_CA_SECRET:-}" ]; then
      print_info "Dropping the recorded GitLab CA Secret '${PARAM_GITOPS_CA_SECRET}': this run's GitLab host is gitlab.com, which uses the public CAs."
      PARAM_GITOPS_CA_SECRET=""
    fi
  fi
  validate_gitops_ca_inputs "${DEFAULT_GITOPS_CA_SECRET:-gitlab-forge-ca}"
}

# The token inputs every forge with a token shares: the Secret's name, and the
# write and read token sources. The Secret's name defaults to the forge's.
validate_gitops_token_inputs() {
  PARAM_GITLAB_TOKEN_SECRET="${PARAM_GITLAB_TOKEN_SECRET:-$(default_gitops_token_secret "${PARAM_GITOPS_FORGE:-github}")}"
  if ! [[ "${PARAM_GITLAB_TOKEN_SECRET:-}" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$ ]]; then
    print_error "--gitlab-token-secret must be a valid Kubernetes Secret name (got '${PARAM_GITLAB_TOKEN_SECRET:-}')."
    return 1
  fi
  if [ -n "${PARAM_GITLAB_TOKEN_FILE:-}" ]; then
    # Any readable source, not only a regular file: /dev/stdin and a process
    # substitution (<(pass show ...)) keep the token off the disk altogether.
    # Expanded here because this runs before installer_common.sh is sourced.
    case "$PARAM_GITLAB_TOKEN_FILE" in
      \~/*) PARAM_GITLAB_TOKEN_FILE="${HOME}/${PARAM_GITLAB_TOKEN_FILE#\~/}" ;;
    esac
    check_gitlab_token_source "--gitlab-token-file" "$PARAM_GITLAB_TOKEN_FILE" || return 1
  fi
  if [ -n "${PARAM_GITLAB_READ_TOKEN_FILE:-}" ]; then
    case "$PARAM_GITLAB_READ_TOKEN_FILE" in
      \~/*) PARAM_GITLAB_READ_TOKEN_FILE="${HOME}/${PARAM_GITLAB_READ_TOKEN_FILE#\~/}" ;;
    esac
    check_gitlab_token_source "GITLAB_READ_TOKEN_FILE" "$PARAM_GITLAB_READ_TOKEN_FILE" || return 1
    # One source for both tokens is refused. A stream such as /dev/stdin
    # cannot carry two tokens, and one file would store the write token as the
    # read token. -ef also catches a second name for the same file or stream.
    if [ -n "${PARAM_GITLAB_TOKEN_FILE:-}" ] && {
      [ "$PARAM_GITLAB_TOKEN_FILE" = "$PARAM_GITLAB_READ_TOKEN_FILE" ] ||
        [ "$PARAM_GITLAB_TOKEN_FILE" -ef "$PARAM_GITLAB_READ_TOKEN_FILE" ] || {
        gitlab_token_source_is_stdin "$PARAM_GITLAB_TOKEN_FILE" &&
          gitlab_token_source_is_stdin "$PARAM_GITLAB_READ_TOKEN_FILE"
      }
    }; then
      print_error "--gitlab-token-file ('${PARAM_GITLAB_TOKEN_FILE}') and GITLAB_READ_TOKEN_FILE ('${PARAM_GITLAB_READ_TOKEN_FILE}') name the same source. Give each token its own file or stream."
      return 1
    fi
  fi
}

# True when PATH is one of the literal names of this process's standard input.
# Two such names are one stream even where -ef cannot tell (a pipe on stdin).
gitlab_token_source_is_stdin() {
  case "$1" in
    /dev/stdin | /dev/fd/0 | /proc/self/fd/0) return 0 ;;
  esac
  return 1
}

# Checks the GitLab token source PATH, which messages call LABEL: it must be
# readable and not a directory. A regular file can be read now and again after
# the apply, so an empty one stops the run here, before anything is built. A
# one-shot source (/dev/stdin, /dev/fd/N, a process substitution) is not read
# here: a read can use it up, so the Secret's writer checks it after the apply.
check_gitlab_token_source() {
  local label="$1" path="$2"
  if [ ! -r "$path" ] || [ -d "$path" ]; then
    print_error "${label} '${path}' is not readable."
    return 1
  fi
  if gitops_source_is_rereadable "$path"; then
    local early_token=""
    IFS= read -r -d '' early_token <"$path" || true
    early_token="$(gitlab_token_strip "$early_token")"
    if [ -z "$early_token" ]; then
      print_error "${label} '${path}' is empty."
      return 1
    fi
    early_token=""
  fi
}

# The checks a private CA's inputs get on either forge: the CA file is
# readable and, when it can be read twice, holds a certificate and no private
# key; the Secret's name defaults to DEFAULT_NAME and is a Kubernetes name. Run
# only for a host that may have a private CA.
validate_gitops_ca_inputs() {
  local default_name="$1"
  if [ -n "${PARAM_GITOPS_CA_FILE:-}" ]; then
    case "$PARAM_GITOPS_CA_FILE" in
      \~/*) PARAM_GITOPS_CA_FILE="${HOME}/${PARAM_GITOPS_CA_FILE#\~/}" ;;
    esac
    if [ ! -r "$PARAM_GITOPS_CA_FILE" ] || [ -d "$PARAM_GITOPS_CA_FILE" ]; then
      print_error "--gitops-ca-file '${PARAM_GITOPS_CA_FILE}' is not readable."
      # An interview answer is cleared, so the next pass can answer "none":
      # its prompt offers no default.
      [ "${PARAM_GITOPS_CA_FILE_FROM_FLAG:-false}" = "true" ] || PARAM_GITOPS_CA_FILE=""
      return 1
    fi
    # A regular file is checked now, before the apply records the Secret's
    # name in install.env, the tfvars and the CR. /dev/stdin, /dev/fd/N and a
    # process substitution can be read only once, so they are checked when
    # they are read, after the apply.
    if gitops_source_is_rereadable "$PARAM_GITOPS_CA_FILE"; then
      local pem_problem
      pem_problem="$(gitops_ca_pem_problem "$(cat "$PARAM_GITOPS_CA_FILE")")"
      if [ -n "$pem_problem" ]; then
        print_error "--gitops-ca-file '${PARAM_GITOPS_CA_FILE}' ${pem_problem}"
        [ "${PARAM_GITOPS_CA_FILE_FROM_FLAG:-false}" = "true" ] || PARAM_GITOPS_CA_FILE=""
        return 1
      fi
    fi
    PARAM_GITOPS_CA_SECRET="${PARAM_GITOPS_CA_SECRET:-$default_name}"
  fi
  # A name from install.env or the environment is held to the rule the CRD,
  # the chart and Terraform hold it to, here, where the message names the key.
  if [ -n "${PARAM_GITOPS_CA_SECRET:-}" ] &&
    { [ "${#PARAM_GITOPS_CA_SECRET}" -gt 253 ] ||
      ! [[ "$PARAM_GITOPS_CA_SECRET" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$ ]]; }; then
    print_error "GITOPS_CA_SECRET must be a valid Kubernetes Secret name (got '${PARAM_GITOPS_CA_SECRET}')."
    return 1
  fi
  return 0
}

# The domains where GitHub runs its own services, which are never a GitHub
# Enterprise Server: the github provider's ReservedDomains
# (k8s-operator/api/v1alpha1/gitprovider.go), as the chart mirrors them.
GITHUB_RESERVED_HOST_RE='(^|\.)(github\.com|githubusercontent\.com|githubassets\.com|githubapp\.com|github\.io|github\.dev|ghe\.com)$'

# The GitHub inputs: no GitLab token, and, with --gitops-host, a GitHub
# Enterprise Server host, its optional private CA, and an organization and a
# repository name on it. A github.com spelling is the default host, so it
# clears the host: that is how a recorded GitHub Enterprise Server install
# switches back to github.com.
validate_github_forge_flags() {
  if [ -n "${PARAM_GITLAB_TOKEN_FILE:-}" ]; then
    print_error "--gitlab-token-file (--gitops-token-file) applies only with --gitops-forge=gitlab, bitbucket or bitbucket-datacenter."
    return 1
  fi
  if [ -n "${PARAM_GITLAB_READ_TOKEN_FILE:-}" ]; then
    print_error "GITLAB_READ_TOKEN_FILE (GITOPS_READ_TOKEN_FILE) applies only with --gitops-forge=gitlab, bitbucket or bitbucket-datacenter."
    return 1
  fi
  case "${PARAM_GITOPS_HOST:-}" in
    github.com|www.github.com|ssh.github.com)
      print_info "'${PARAM_GITOPS_HOST}' is github.com, the default GitHub host: this run's GitOps forge is github.com."
      PARAM_GITOPS_HOST=""
      ;;
  esac
  local host="${PARAM_GITOPS_HOST:-}"
  # The App was created on the GitHub host install.env records, and its KMS
  # key holds that App's private key. On another host the minter would sign
  # as an App the host does not know, and install.sh imports a key only into
  # a key with no ENABLED version, so a move of host needs the new host's App
  # and a new key.
  if [ "${INSTALL_ENV_RECORDS_GITHUB_APP:-false}" = "true" ] && [ "${PARAM_GITOPS_RECORDED_FORGE:-github}" = "github" ]; then
    local recorded_host="${PARAM_GITOPS_RECORDED_HOST:-}"
    local default_ring="${DEFAULT_KMS_KEYRING:-github-token-minter-keyring}" default_key="${DEFAULT_KMS_KEY:-github-token-minter-key}"
    # The new host's App: an App ID that --github-app-id gives and that is not
    # the recorded one (a PEM alone, or the recorded ID given again, keeps the
    # old App), and a KMS key other than the recorded one.
    if [ "$host" != "$recorded_host" ] &&
      { [ "${PARAM_GITHUB_APP_ID_FROM_FLAG:-false}" != "true" ] ||
        [ "${PARAM_GITHUB_APP_ID:-}" = "${PARAM_RECORDED_GITHUB_APP_ID:-}" ] ||
        [ "${PARAM_KMS_KEYRING:-$default_ring}/${PARAM_KMS_KEY:-$default_key}" = "${PARAM_RECORDED_KMS_KEYRING:-$default_ring}/${PARAM_RECORDED_KMS_KEY:-$default_key}" ]; }; then
      print_error "This install's GitHub App was created on ${recorded_host:-github.com}, and an App belongs to one GitHub host. To move the install to ${host:-github.com}, give the App on that host with --github-app-id (its App ID, not the recorded one) and --github-pem-path, and a new Cloud KMS key for its private key with --kms-key (INSTALL.md, \"Switch between github.com and a GitHub Enterprise Server\")."
      return 1
    fi
    # The recorded private key path is the old App's key. Imported into the
    # new key, it would sign as the old App, so a move that gives no
    # --github-pem-path imports nothing and records no path.
    if [ "$host" != "$recorded_host" ] && [ "${PARAM_GITHUB_PEM_PATH_FROM_FLAG:-false}" != "true" ] &&
      [ -n "${PARAM_GITHUB_PEM_PATH:-}" ] && [ "$PARAM_GITHUB_PEM_PATH" = "${PARAM_RECORDED_GITHUB_PEM_PATH:-}" ]; then
      print_info "Dropping the recorded GITHUB_PEM_PATH: it is the private key of the App on ${recorded_host:-github.com}. Give the new App's key with --github-pem-path."
      PARAM_GITHUB_PEM_PATH=""
    fi
  fi
  if [ -z "$host" ]; then
    # github.com presents a certificate that the public CAs sign, and a
    # private CA must never vouch for it.
    if [ -n "${PARAM_GITOPS_CA_FILE:-}" ]; then
      print_error "--gitops-ca-file is for a GitHub Enterprise Server or a self-managed GitLab: give its hostname with --gitops-host. github.com uses the public CAs."
      return 1
    fi
    if [ -n "${PARAM_GITOPS_CA_SECRET:-}" ]; then
      print_info "Dropping the recorded CA Secret '${PARAM_GITOPS_CA_SECRET}': this run's GitHub host is github.com, which uses the public CAs."
      PARAM_GITOPS_CA_SECRET=""
    fi
    return 0
  fi
  if ! [[ "$host" =~ $GITLAB_HOST_RE ]] || [ "${#host}" -gt 253 ]; then
    print_error "--gitops-host must be a bare lowercase hostname, with no scheme, path or port (got '${host}')."
    return 1
  fi
  if [[ "$host" =~ $GITHUB_RESERVED_HOST_RE ]]; then
    print_error "'${host}' is a host that GitHub operates, not a GitHub Enterprise Server. For github.com, leave --gitops-host unset."
    return 1
  fi
  if [[ "$host" =~ (^|\.)gitlab\.com$ ]]; then
    print_error "'${host}' is a GitLab host, not a GitHub Enterprise Server. For GitLab, pass --gitops-forge=gitlab."
    return 1
  fi
  if [[ "$host" =~ $BITBUCKET_RESERVED_HOST_RE ]]; then
    print_error "'${host}' is a Bitbucket or Atlassian host, not a GitHub Enterprise Server. For Bitbucket Cloud, pass --gitops-forge=bitbucket."
    return 1
  fi
  # The repository is named by its organization and name on the instance, as
  # on github.com: the composition declares the forge with the organization
  # as its namespace, and the chart holds it to GitHub's owner grammar.
  if [ -n "${PARAM_GITOPS_ORG:-}" ] && ! [[ "$PARAM_GITOPS_ORG" =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,37}[A-Za-z0-9])?$ ]]; then
    print_error "--gitops-org must be a GitHub organization name on ${host} (got '${PARAM_GITOPS_ORG}')."
    return 1
  fi
  if [ -n "${PARAM_GITOPS_REPO:-}" ] &&
    { ! [[ "$PARAM_GITOPS_REPO" =~ ^[A-Za-z0-9._-]+$ ]] || [ "$PARAM_GITOPS_REPO" = "." ] || [ "$PARAM_GITOPS_REPO" = ".." ]; }; then
    print_error "--gitops-repo must be the repository's name on ${host}, with the organization in --gitops-org (got '${PARAM_GITOPS_REPO}')."
    return 1
  fi
  if [ "${PARAM_NON_INTERACTIVE:-false}" = "true" ] && [ -z "${PARAM_GITOPS_ORG:-}" ]; then
    print_error "A GitHub Enterprise Server install needs --gitops-org: the organization that owns the GitOps repository on ${host}."
    return 1
  fi
  validate_gitops_ca_inputs "${DEFAULT_GITHUB_CA_SECRET:-github-forge-ca}"
}

# True when HOST is a self-managed GitLab: not empty and not gitlab.com in
# either spelling. The one definition the interview and the validator share.
gitlab_host_is_self_managed() {
  case "${1:-}" in
    ""|gitlab.com|www.gitlab.com) return 1 ;;
  esac
  return 0
}

# Why PEM text cannot be stored as a forge's CA, or "" when it can: it holds
# no certificate, or it holds a private key. A CA's private key never goes in
# the CA Secret: anyone who can read that Secret could sign with it.
gitops_ca_pem_problem() {
  local pem="$1"
  if [[ "$pem" != *"-----BEGIN CERTIFICATE-----"* ]]; then
    printf '%s' "holds no PEM certificate (-----BEGIN CERTIFICATE-----); nothing was stored."
  elif [[ "$pem" == *"PRIVATE KEY"* ]]; then
    printf '%s' "holds a private key. Give the CA certificate alone; nothing was stored."
  fi
}

# Writes the token on stdin into Secret NAME, under KEY, as field manager
# MANAGER. The object sent holds KEY alone, so the apply leaves the other key
# as it is (see GITLAB_TOKEN_FIELD_MANAGER). Server-side apply,
# because a client-side apply copies the whole object, token included, into
# the kubectl.kubernetes.io/last-applied-configuration annotation, where
# anyone who can read the Secret's metadata reads it again. Both kubectl
# processes have their stderr discarded: a failed request echoes the object it
# was sent, and that object carries the token. A failure prints a fixed
# message and kubectl's exit codes, never kubectl's text.
apply_gitlab_token_secret() {
  local name="$1" namespace="$2" context="$3" key="$4" manager="$5"
  kubectl create secret generic "$name" -n "$namespace" --context "$context" \
    --from-file="${key}=/dev/stdin" --dry-run=client -o yaml 2>/dev/null |
    kubectl apply --server-side --force-conflicts --field-manager="$manager" \
      -n "$namespace" --context "$context" -f - >/dev/null 2>&1
  local rcs=("${PIPESTATUS[@]}")
  if [ "${rcs[0]}" -ne 0 ] || [ "${rcs[1]}" -ne 0 ]; then
    print_error "Could not write key '${key}' of the $(gitops_forge_label "${GITOPS_FORGE:-gitlab}") token Secret '${name}' in namespace ${namespace} (kubectl exit codes: create ${rcs[0]}, apply ${rcs[1]}). kubectl's output is withheld because it can carry the token."
    return 1
  fi
}

# github.com presents a certificate the public CAs sign, and the later flag
# check refuses a CA file with no host. Called by the forge menu's github.com
# and no-repository answers, and by the Enterprise Server answer when the
# entered host is a github.com spelling: an exported GITOPS_CA_FILE is dropped
# without a word, as the GitLab validator drops one for gitlab.com (a CA file
# is never prompted for a github.com host; for an Enterprise Server host, the
# validator's refusal puts the entry value back); one given by flag is dropped
# with a line, since refusing it after the whole interview would be the
# alternative. The CA Secret name goes with it (whether derived from an exported
# file or named in the environment): a recorded forge, org, App or host flag
# settles the forge before the menu, and the later flag check would otherwise
# report it dropped as a recorded one.
drop_gitops_ca_file_for_github_com() {
  if [ -n "${PARAM_GITOPS_CA_FILE:-}" ] && [ "${PARAM_GITOPS_CA_FILE_FROM_FLAG:-false}" = "true" ]; then
    print_info "Dropping --gitops-ca-file '${PARAM_GITOPS_CA_FILE}': this run's GitOps forge is github.com, which uses the public CAs."
  fi
  PARAM_GITOPS_CA_FILE=""
  PARAM_GITOPS_CA_SECRET=""
}

# The forge question, asked only when nothing has settled the forge: github.com,
# a GitHub Enterprise Server (its host and an optional CA file, asked until
# the validator accepts them), GitLab, whose own questions follow in main, or
# no repository at all. The last answer sets GITOPS_INTERVIEW_DECLINED, and
# main then takes the same arm as "Skip for now" in the repository menu, so
# an operator who wants no GitOps repository is not made to name a forge
# first. An empty Enterprise Server hostname comes back to this menu rather
# than asking for the hostname again: before this, an operator who picked
# option 2 by mistake could only leave with Ctrl-C.
ask_gitops_forge() {
  if [ "$PARAM_NON_INTERACTIVE" = "true" ] || [ "${PARAM_GITOPS_FORGE_GIVEN:-false}" = "true" ]; then
    return 0
  fi
  local forge_choice="1"
  [ "$PARAM_GITOPS_FORGE" = "github" ] && [ -n "${PARAM_GITOPS_HOST:-}" ] && forge_choice="2"
  [ "$PARAM_GITOPS_FORGE" = "gitlab" ] && forge_choice="3"
  # What the menu was first shown over. An option 2 attempt the validator
  # refuses puts these back, so the next answer -- option 2 again, github.com
  # or no repository -- starts from here and not from the refused host and
  # CA file. The hostname and CA prompts' defaults are what the menu was shown
  # over on the first attempt and nothing after a refusal: prompt_read
  # substitutes a default for an empty answer, so a refused host or file offered
  # again would make enter resubmit it instead of returning to the menu.
  local host_on_entry="${PARAM_GITOPS_HOST:-}" ca_file_on_entry="${PARAM_GITOPS_CA_FILE:-}"
  local ca_secret_on_entry="${PARAM_GITOPS_CA_SECRET:-}"
  local ghes_host="${PARAM_GITOPS_HOST:-}" ghes_ca_file="${PARAM_GITOPS_CA_FILE:-}"
  while true; do
    prompt_menu "Where does the GitOps repository live?" \
      "GitHub (github.com)" \
      "GitHub Enterprise Server (a GitHub host that you run)" \
      "GitLab (gitlab.com or self-managed)" \
      "Nowhere yet: install without a GitOps repository (you can connect one later)" \
      forge_choice
    case "$forge_choice" in
      4)
        # The same install as option 1, with the repository menu declined:
        # github.com, no host, and no CA file.
        PARAM_GITOPS_FORGE="github"
        PARAM_GITOPS_HOST=""
        drop_gitops_ca_file_for_github_com
        GITOPS_INTERVIEW_DECLINED="true"
        return 0
        ;;
      3)
        PARAM_GITOPS_FORGE="gitlab"
        return 0
        ;;
      2)
        prompt_read "GitHub Enterprise Server hostname (for example github.example.com)" ghes_host "$ghes_host"
        if [ -z "$ghes_host" ]; then
          print_error "A GitHub Enterprise Server install needs the instance's hostname. Choose 'Nowhere yet' to install without a GitOps repository."
          # With no terminal every answer is the same default, so asking
          # again would spin.
          has_controlling_tty || exit 1
          continue
        fi
        PARAM_GITOPS_FORGE="github"
        PARAM_GITOPS_HOST="$ghes_host"
        case "$PARAM_GITOPS_HOST" in
          github.com|www.github.com|ssh.github.com)
            drop_gitops_ca_file_for_github_com
            ;;
          *)
            if [ "${PARAM_GITOPS_CA_FILE_FROM_FLAG:-false}" != "true" ]; then
              local ca_prompt="PEM CA file that signed the instance's certificate"
              if [ -n "$ghes_ca_file" ]; then
                ca_prompt="$ca_prompt (empty keeps the file; a path replaces it)"
              elif [ -z "$ca_file_on_entry" ] && [ -n "$PARAM_GITOPS_CA_SECRET" ]; then
                ca_prompt="$ca_prompt (empty keeps Secret '$PARAM_GITOPS_CA_SECRET'; a path replaces it)"
              else
                ca_prompt="$ca_prompt (empty if a public CA signed it)"
              fi
              prompt_read "$ca_prompt" PARAM_GITOPS_CA_FILE "$ghes_ca_file"
              # An empty answer means a public CA signed the certificate: clear
              # any Secret name the early flag check derived from an exported file.
              # Leave an operator-named Secret alone if it arrived without a file.
              if [ -z "$PARAM_GITOPS_CA_FILE" ] && [ -n "$ca_file_on_entry" ]; then
                PARAM_GITOPS_CA_SECRET=""
              fi
            fi
            ;;
        esac
        if validate_gitops_forge_flags; then
          # A github.com spelling clears the host: the install is then github.com.
          if [ -n "${PARAM_GITOPS_HOST:-}" ]; then
            print_info "Create the GitHub App on ${PARAM_GITOPS_HOST}, not on github.com: an App belongs to one GitHub host."
          fi
          return 0
        fi
        # The validator refused the host or the CA file: the menu comes back
        # as it was first shown, with option 2 still selected, and enter asks
        # for them again with no default. Options 1 and 4 clear the host and
        # CA file themselves; option 3 does not, and without this it would
        # offer the refused Enterprise Server host as the GitLab host's default.
        ghes_host=""
        ghes_ca_file=""
        PARAM_GITOPS_HOST="$host_on_entry"
        if [ "${PARAM_GITOPS_CA_FILE_FROM_FLAG:-false}" != "true" ]; then
          PARAM_GITOPS_CA_FILE="$ca_file_on_entry"
          PARAM_GITOPS_CA_SECRET="$ca_secret_on_entry"
        fi
        has_controlling_tty || exit 1
        ;;
      *)
        PARAM_GITOPS_FORGE="github"
        PARAM_GITOPS_HOST=""
        drop_gitops_ca_file_for_github_com
        return 0
        ;;
    esac
  done
}

# The CA file the organization check may hand to curl: --gitops-ca-file when
# it can be read again later, and nothing for a one-shot source, which only
# the CA Secret may read. Without a CA, the check on a host behind a private
# CA cannot verify the host, and it warns and goes on.
gitops_ca_file_for_check() {
  if [ -n "${PARAM_GITOPS_CA_FILE:-}" ] && gitops_source_is_rereadable "$PARAM_GITOPS_CA_FILE"; then
    printf '%s' "$PARAM_GITOPS_CA_FILE"
  fi
}

# True when PATH is a file the installer can read now and again later: a
# regular file that is not a descriptor path (/dev/fd/N, /dev/stdin,
# /dev/stdout, /dev/stderr, /proc/...), also after symlinks are resolved.
# /dev/stdin, /dev/fd/N and a process substitution can be a redirected regular
# file, and `[ -f ]` is then true. On macOS, opening /dev/fd/N shares the
# descriptor's offset, so an early read moves it to the end and the read after
# the apply finds nothing. Such a source is read only after the apply.
gitops_source_is_rereadable() {
  local path="$1" target="" dir="" hops=0
  [ -f "$path" ] || return 1
  # Every hop of a symlink chain is checked, not only its end: on Linux,
  # /dev/stdin resolves through /proc/self/fd/0 to the redirected file itself.
  # The directory part is made physical at each hop, so `//dev/fd/9`,
  # `/./dev/fd/9`, a relative path and a symlinked directory are judged by
  # where they lead. Only the paths that can share a descriptor's offset are
  # refused; another file under /dev keeps the early check.
  while :; do
    dir="$(cd -P -- "$(dirname -- "$path")" 2>/dev/null && pwd -P)" || return 1
    path="${dir%/}/$(basename -- "$path")"
    case "$path" in
      /dev/fd/* | /dev/stdin | /dev/stdout | /dev/stderr | /proc/* | \
        //dev/fd/* | //dev/stdin | //dev/stdout | //dev/stderr | //proc/*)
        return 1
        ;;
    esac
    [ -L "$path" ] || return 0
    hops=$((hops + 1))
    [ "$hops" -le 40 ] || return 1
    target="$(readlink -- "$path" 2>/dev/null)" || return 1
    case "$target" in
      /*) path="$target" ;;
      *) path="${dir%/}/$target" ;;
    esac
  done
}

# A token as GitLab issues it is one line; a file or a paste often carries a
# trailing newline, a CR, or spaces around it. All whitespace goes.
gitlab_token_strip() {
  local t="$1"
  t="${t//[[:space:]]/}"
  printf '%s' "$t"
}

# Creates (or replaces) the Secret the forge's caBundleRef names (a self-managed
# GitLab's or a GitHub Enterprise Server's), from
# --gitops-ca-file, under the key ca.crt. A CA certificate is public, but it
# goes in a Secret for its integrity: changing it then needs the rights that
# changing a Secret needs. Server-side apply, as for the GitLab token, so no
# last-applied copy is kept. The file is read once, here: a process
# substitution cannot be read twice. It must hold at least one PEM certificate
# and no private key. Without a file, an existing Secret is kept, and a missing
# one is named, because until it exists every call to the forge fails on its
# certificate.
create_gitops_ca_secret() {
  local namespace="$1" context="$2"
  local name="${GITOPS_CA_SECRET:-}"
  [ -n "$name" ] || return 0
  local label
  label="$(gitops_forge_label "${GITOPS_FORGE:-github}")"
  [ "${GITOPS_FORGE:-github}" = "github" ] && label="GitHub Enterprise Server"
  # Set when this call writes the Secret, so the caller can restart what
  # reads the CA only when it starts.
  GITOPS_CA_SECRET_WRITTEN="false"
  local how="  kubectl create secret generic ${name} -n ${namespace} --context ${context} --from-file=ca.crt=<path-to-ca.pem> --dry-run=client -o yaml | kubectl apply --server-side -f -"
  if [ -z "${PARAM_GITOPS_CA_FILE:-}" ]; then
    if ! kubectl get secret "$name" -n "$namespace" --context "$context" >/dev/null 2>&1; then
      print_warning "Secret '${name}' with the ${label} CA does not exist, so the agent cannot verify the ${label} host's certificate yet."
      print_info "Create it; the agent picks it up with no restart:"
      print_info "$how"
      print_github_minter_ca_restart_hint "$namespace" "$context"
    fi
    return 0
  fi
  local pem="" pem_problem=""
  IFS= read -r -d '' pem <"$PARAM_GITOPS_CA_FILE" || true
  pem_problem="$(gitops_ca_pem_problem "$pem")"
  if [ -n "$pem_problem" ]; then
    # Only a one-shot source (/dev/stdin, a process substitution) reaches
    # here with bad content: a regular file was checked before the apply. The
    # apply has named the Secret already, so say how to create it and go on to
    # the health checks, as a missing token does.
    print_error "--gitops-ca-file '${PARAM_GITOPS_CA_FILE}' ${pem_problem}"
    print_warning "The agent cannot verify the ${label} host's certificate until Secret '${name}' exists. Create it; the agent picks it up with no restart:"
    print_info "$how"
    print_github_minter_ca_restart_hint "$namespace" "$context"
    return 0
  fi
  printf '%s' "$pem" | kubectl create secret generic "$name" -n "$namespace" --context "$context" \
    --from-file=ca.crt=/dev/stdin --dry-run=client -o yaml 2>/dev/null |
    kubectl apply --server-side --force-conflicts --field-manager=kube-agents-installer \
      -n "$namespace" --context "$context" -f - >/dev/null 2>&1
  local rcs=("${PIPESTATUS[@]}")
  if [ "${rcs[1]}" -ne 0 ] || [ "${rcs[2]}" -ne 0 ]; then
    print_error "Could not write the ${label} CA Secret '${name}' in namespace ${namespace} (kubectl exit codes: create ${rcs[1]}, apply ${rcs[2]})."
    return 1
  fi
  GITOPS_CA_SECRET_WRITTEN="true"
  print_success "${label} CA stored in Secret '${name}' (namespace ${namespace})."
}

# On a GitHub Enterprise Server, the token minter reads the CA too, but only
# when it starts: Go loads the system roots, SSL_CERT_DIR included, once. So a
# CA Secret created after the minter started needs a restart of the minter.
print_github_minter_ca_restart_hint() {
  local namespace="$1" context="$2"
  [ "${GITOPS_FORGE:-github}" = "github" ] || return 0
  print_info "Then restart the token minter, which reads the CA when it starts:"
  print_info "  kubectl rollout restart deployment/${GITHUB_MINTER_DEPLOYMENT} -n ${namespace} --context ${context}"
}

# Restarts the token minter after create_gitops_ca_secret wrote a GitHub
# Enterprise Server's CA, so that the minter reads it. Nothing to do when the
# install runs no minter. A failed restart is a warning: the CA Secret is in
# place, and the next restart reads it.
restart_github_minter_for_ca() {
  local namespace="$1" context="$2"
  [ "${GITOPS_CA_SECRET_WRITTEN:-false}" = "true" ] || return 0
  kubectl get deployment "$GITHUB_MINTER_DEPLOYMENT" -n "$namespace" --context "$context" >/dev/null 2>&1 || return 0
  if kubectl rollout restart deployment/"$GITHUB_MINTER_DEPLOYMENT" -n "$namespace" --context "$context" >/dev/null 2>&1; then
    print_info "Restarted the token minter so that it reads the CA."
  else
    print_warning "Could not restart the token minter, which reads the CA when it starts. Restart it:"
    print_info "  kubectl rollout restart deployment/${GITHUB_MINTER_DEPLOYMENT} -n ${namespace} --context ${context}"
  fi
}

# Writes the `token` key of the Secret the GitLab forge's credentialsRef names
# (field manager GITLAB_TOKEN_FIELD_MANAGER, so a read-token key stays), in
# the agent's namespace, after the apply has made the namespace. The token
# reaches kubectl through a pipe -- read from the named source, or from a
# no-echo prompt, into a local that is cleared at once -- so it is never in
# argv, an exported variable, a file this installer writes, or its output. The
# broker reads the token on every call, so a Secret created after the agent
# started needs no restart.
create_gitlab_token_secret() {
  local namespace="$1" context="$2"
  local name="${GITLAB_TOKEN_SECRET:-$(default_gitops_token_secret "${GITOPS_FORGE:-gitlab}")}"
  local label
  label="$(gitops_forge_label "${GITOPS_FORGE:-gitlab}")"
  local exists="false" token="" rc=0
  # The write token's key, not the Secret: a Secret that holds only the
  # read-token key has no write token to keep.
  if [ -n "$(kubectl get secret "$name" -n "$namespace" --context "$context" \
    -o "jsonpath={.data.${GITLAB_TOKEN_SECRET_KEY}}" 2>/dev/null)" ]; then
    exists="true"
  fi
  if [ -n "${PARAM_GITLAB_TOKEN_FILE:-}" ]; then
    # read, a builtin: the token never passes through another process's argv.
    # -d '' reads to end of input; its status at EOF is 1, which is expected.
    IFS= read -r -d '' token <"$PARAM_GITLAB_TOKEN_FILE" || true
    token="$(gitlab_token_strip "$token")"
    if [ -z "$token" ]; then
      print_error "The ${label} token source '${PARAM_GITLAB_TOKEN_FILE}' is empty; nothing was stored."
      return 1
    fi
    printf '%s' "$token" | apply_gitlab_token_secret "$name" "$namespace" "$context" "$GITLAB_TOKEN_SECRET_KEY" "$GITLAB_TOKEN_FIELD_MANAGER" || rc=$?
    token=""
    unset token
    [ "$rc" -eq 0 ] || return 1
    print_success "${label} token stored in Secret '${name}' (namespace ${namespace})."
    return 0
  fi
  if [ "${PARAM_GITOPS_TOKEN_MUST_REPLACE:-false}" = "true" ] && [ "$exists" = "true" ]; then
    # A forge switch: the Secret holds the other forge's token, so keeping it
    # is not offered.
    print_warning "Secret '${name}' holds the token of the forge this install used before. Give the ${label} token now."
    exists="false"
  fi
  if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
    if [ "${PARAM_GITOPS_TOKEN_MUST_REPLACE:-false}" = "true" ]; then
      print_error "Secret '${name}' holds the token of the forge this install used before, and this run has no terminal to ask for the ${label} token. Re-run with --gitops-token-file."
      return 1
    fi
    if [ "$exists" = "true" ]; then
      print_info "Keeping the existing ${label} token Secret '${name}'."
    else
      local flag="--gitops-token-file"
      [ "${GITOPS_FORGE:-gitlab}" = "gitlab" ] && flag="--gitlab-token-file"
      print_warning "No ${label} token was given (${flag}), so the agent cannot reach ${label} yet."
      print_info "Create the Secret yourself; the agent picks it up with no restart:"
      print_info "  kubectl create secret generic ${name} -n ${namespace} --context ${context} --from-file=token=<path-to-token-file> --dry-run=client -o yaml | kubectl apply --server-side -f -"
    fi
    return 0
  fi
  if [ "$exists" = "true" ]; then
    local replace_choice="1"
    prompt_menu "A ${label} token Secret '${name}' already exists." \
      "Keep it" \
      "Replace it with a new token" \
      replace_choice
    if [ "$replace_choice" = "1" ]; then
      print_info "Keeping the existing ${label} token Secret '${name}'."
      return 0
    fi
  fi
  local scopes="scopes: api, write_repository"
  case "${GITOPS_FORGE:-gitlab}" in
    bitbucket) scopes="an API token with the read and write repository and pull request scopes, or an access token" ;;
    bitbucket-datacenter) scopes="a project HTTP access token with Repository write" ;;
  esac
  print_info "Paste the ${label} access token (${scopes}). It is not echoed and not saved anywhere but the Secret."
  read -r -s token </dev/tty || true
  echo "" >/dev/tty
  token="$(gitlab_token_strip "$token")"
  if [ -z "$token" ]; then
    if [ "${PARAM_GITOPS_TOKEN_MUST_REPLACE:-false}" = "true" ]; then
      # A forge switch: an empty answer would leave the old forge's token.
      print_error "No ${label} token entered. Secret '${name}' still holds the token of the forge this install used before, and the agent would send it to ${label}. Re-run with --gitops-token-file, or enter the token."
      return 1
    fi
    print_warning "No token entered; nothing was stored. Create Secret '${name}' later (see the install guide)."
    return 0
  fi
  printf '%s' "$token" | apply_gitlab_token_secret "$name" "$namespace" "$context" "$GITLAB_TOKEN_SECRET_KEY" "$GITLAB_TOKEN_FIELD_MANAGER" || rc=$?
  token=""
  unset token
  [ "$rc" -eq 0 ] || return 1
  print_success "${label} token stored in Secret '${name}' (namespace ${namespace})."
}

# Writes the read-only token from GITLAB_READ_TOKEN_FILE into the key
# "read-token" of the same Secret. The broker presents it only to clone
# context repositories, never on a write. The token travels as in
# create_gitlab_token_secret. Without a file, nothing is applied, so an
# existing read token stays in place.
create_gitlab_read_token_secret() {
  local namespace="$1" context="$2"
  local name="${GITLAB_TOKEN_SECRET:-$(default_gitops_token_secret "${GITOPS_FORGE:-gitlab}")}"
  local label
  label="$(gitops_forge_label "${GITOPS_FORGE:-gitlab}")"
  local token="" rc=0
  if [ -z "${PARAM_GITLAB_READ_TOKEN_FILE:-}" ]; then
    # A forge switch that keeps the old Secret: its read-token key is the old
    # forge's, and the broker would present it to the new forge's host.
    # Not for a Secret this run named (--gitops-token-secret, or a name typed
    # at the interview's prompt): the administrator put the new forge's
    # tokens there, read token included.
    if [ -n "${PARAM_GITOPS_OLD_TOKEN_SECRET:-}" ] && [ "$name" = "$PARAM_GITOPS_OLD_TOKEN_SECRET" ] &&
      [ "${PARAM_GITLAB_TOKEN_SECRET_FROM_FLAG:-false}" != "true" ] &&
      [ -n "$(kubectl get secret "$name" -n "$namespace" --context "$context" \
        -o "jsonpath={.data.${GITLAB_READ_TOKEN_SECRET_KEY}}" 2>/dev/null)" ]; then
      if ! kubectl patch secret "$name" -n "$namespace" --context "$context" --type json \
        -p "[{\"op\":\"remove\",\"path\":\"/data/${GITLAB_READ_TOKEN_SECRET_KEY}\"}]" >/dev/null 2>&1; then
        print_error "Could not remove key ${GITLAB_READ_TOKEN_SECRET_KEY} from Secret '${name}'. It holds the read token of the forge this install used before. Remove it: kubectl patch secret ${name} -n ${namespace} --type json -p '[{\"op\":\"remove\",\"path\":\"/data/${GITLAB_READ_TOKEN_SECRET_KEY}\"}]'"
        return 1
      fi
      print_info "Removed key ${GITLAB_READ_TOKEN_SECRET_KEY} from Secret '${name}': it held the read token of the forge this install used before. Give the ${label} read token with GITOPS_READ_TOKEN_FILE to read private context repositories."
    fi
    return 0
  fi
  IFS= read -r -d '' token <"$PARAM_GITLAB_READ_TOKEN_FILE" || true
  token="$(gitlab_token_strip "$token")"
  if [ -z "$token" ]; then
    print_error "The ${label} read token source '${PARAM_GITLAB_READ_TOKEN_FILE}' is empty; nothing was stored."
    return 1
  fi
  printf '%s' "$token" | apply_gitlab_token_secret "$name" "$namespace" "$context" "$GITLAB_READ_TOKEN_SECRET_KEY" "$GITLAB_READ_TOKEN_FIELD_MANAGER" || rc=$?
  token=""
  unset token
  [ "$rc" -eq 0 ] || return 1
  print_success "${label} read token stored in Secret '${name}', key ${GITLAB_READ_TOKEN_SECRET_KEY} (namespace ${namespace})."
}

# Validates that non-interactive minter configuration has either an ENABLED KMS key
# (Path 2: AOT) or a valid PEM file path (Path 1: automated import) whenever there
# is an explicit intention to configure the token minter.
validate_non_interactive_minter_config() {
  local app_id="$1" pem_path="$2" keyring="$3" key="$4" region="$5" project_id="$6" org="${7:-}"
  # If neither App ID nor PEM path is provided, the token minter is omitted (optional feature).
  if [ -z "$app_id" ] && [ -z "$pem_path" ]; then
    return 0
  fi

  # Explicit intention to configure minter exists:
  if [ -n "$pem_path" ] && [ -z "$app_id" ]; then
    print_error "--github-pem-path was provided, but --github-app-id is missing."
    print_info "The GitHub token minter requires both a GitHub App ID and an asymmetric signing key."
    return 1
  fi

  if [ -n "$app_id" ] && [ -z "$org" ]; then
    print_error "GitHub App ID ('${app_id}') was provided in non-interactive mode, but --gitops-org is missing."
    print_info "The GitHub token minter requires an organization to mint installation access tokens for."
    return 1
  fi

  local kms_loc existing_kms_ver=""
  kms_loc="$(derive_kms_location "$region")"
  existing_kms_ver="$(kms_key_enabled_version "$key" "$keyring" "$kms_loc" "$project_id" 2>/dev/null || echo "")"

  if [ -n "$existing_kms_ver" ]; then
    return 0
  fi

  if [ -n "$pem_path" ] && [ ! -f "$pem_path" ]; then
    print_error "GitHub App private key PEM file does not exist or is not a regular file: '${pem_path}'."
    return 1
  fi

  if [ -z "$pem_path" ]; then
    print_error "GitHub App ID ('${app_id}') was provided in non-interactive mode, but no ENABLED KMS key exists in ${keyring}/${key} and no --github-pem-path was provided."
    print_minter_restore_advice "$key" "$keyring" "$kms_loc" "$project_id" ||
      print_info "To enable the token minter, provide --github-pem-path=<path-to-pem> for automated import, or pre-import the private key into Cloud KMS (AOT)."
    # Derived names on a key that doesn't exist are what a re-run gets after an
    # earlier run chose the project-wide default names by flag: install.env
    # records them, and recorded defaults don't count (minter_name_given).
    if [ "${PARAM_KMS_KEYRING_GIVEN:-false}" != "true" ] || [ "${PARAM_KMS_KEY_GIVEN:-false}" != "true" ]; then
      print_info "If an earlier run named this install's key with --kms-keyring and --kms-key, pass both again: install.env doesn't keep a choice of the default names."
    fi
    print_info "To install without the token minter, omit --github-app-id."
    return 1
  fi
  return 0
}

# The half of the PEM decision the early preflight could not make.
#
# A .pem deleted after a successful import is the documented end state, not an
# error: docs/site/src/content/docs/deploy/token-minter.md and
# .agents/skills/install-kube-agents/references/gitops-forges.md both tell the
# operator to remove it. So a missing file is fatal only when the signing key
# has no ENABLED version to fall back on.
#
# A function rather than a block inside main(), because reaching step 8 costs a
# live project and a cluster: inverting the ENABLED test below left all 398
# tests green while it was inline, and no test could reach it to say otherwise.
#
# Reads and clears the global PARAM_GITHUB_PEM_PATH instead of echoing a value.
# The point of resolving it here is that every later consumer in step 8 -- the
# locals the step copies it into, the interview, the non-interactive validator
# -- sees one answer, and a captured stdout would leave the global behind.
#
# Callers must run this below source_provisioning_helpers: derive_kms_location
# and kms_key_enabled_version live in installer_common.sh and
# DEFAULT_KMS_KEYRING in install.defaults.env, and a `curl | bash` run has no
# copy of either before the clone.
resolve_missing_pem_against_kms() {
  local region="$1" project_id="$2"

  if [ -z "$PARAM_GITHUB_PEM_PATH" ] || [ -e "$PARAM_GITHUB_PEM_PATH" ]; then
    return 0
  fi

  local pem_keyring pem_key pem_kms_loc pem_enabled_ver=""
  pem_keyring="${PARAM_KMS_KEYRING:-$DEFAULT_KMS_KEYRING}"
  pem_key="${PARAM_KMS_KEY:-$DEFAULT_KMS_KEY}"
  pem_kms_loc="$(derive_kms_location "$region")"
  pem_enabled_ver="$(kms_key_enabled_version "$pem_key" "$pem_keyring" "$pem_kms_loc" "$project_id" 2>/dev/null || true)"

  if [ -n "$pem_enabled_ver" ]; then
    print_info "Cloud KMS key ${pem_keyring}/${pem_key} already has an ENABLED version (${pem_enabled_ver}); ignoring missing local PEM path '${PARAM_GITHUB_PEM_PATH}'."
    PARAM_GITHUB_PEM_PATH=""
    return 0
  fi

  print_error "GitHub App private key PEM file does not exist: '${PARAM_GITHUB_PEM_PATH}'."
  print_minter_restore_advice "$pem_key" "$pem_keyring" "$pem_kms_loc" "$project_id" || {
    print_info "Cloud KMS key ${pem_keyring}/${pem_key} has no ENABLED version, so the import still needs that file."
    print_info "Point --github-pem-path at the downloaded key, or clear GITHUB_PEM_PATH from install.env to install without the token minter."
  }
  return 1
}

# Enumerates pending existing-cluster mutations for the pre-flight summary
summarize_existing_cluster_mutations() {
  local project_id="$1" cluster_name="$2" region="$3" enable_gvisor="${4:-false}"

  # 1. CMEK database encryption
  local enc_state
  enc_state=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="value(databaseEncryption.state)" 2>/dev/null || echo "")
  if is_valid_cmek_encryption_state "$enc_state"; then
    echo -e "    • ${C_CYAN}CMEK Database Encryption:${C_RESET} ${C_GREEN}Already enabled${C_RESET} ($enc_state)"
  elif is_truthy "${ALLOW_UNENCRYPTED_SECRETS:-false}"; then
    echo -e "    • ${C_CYAN}CMEK Database Encryption:${C_RESET} ${C_YELLOW}Skipped${C_RESET} (ALLOW_UNENCRYPTED_SECRETS=true)"
  elif [ -z "$enc_state" ]; then
    echo -e "    • ${C_CYAN}CMEK Database Encryption:${C_RESET} ${C_YELLOW}Skipped${C_RESET} (could not query cluster encryption state)"
  else
    local keyring="${GKE_DB_KMS_KEYRING:-platform-agent-keyring}" key="${GKE_DB_KMS_KEY:-k8s-secret-encryption-key}"
    echo -e "    • ${C_CYAN}CMEK Database Encryption:${C_RESET} ${C_YELLOW}Will enable${C_RESET} Cloud KMS encryption on control plane (${keyring}/${key}; non-revertible)"
  fi

  # 2. Workload Identity & 3. Node pool metadata
  local is_autopilot pool
  is_autopilot=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="value(autopilot.enabled)" 2>/dev/null || echo "false")
  if [ "$is_autopilot" = "True" ]; then
    echo -e "    • ${C_CYAN}Workload Identity Pool:${C_RESET} ${C_GREEN}Native${C_RESET} (GKE Autopilot)"
    echo -e "    • ${C_CYAN}Node Pool Metadata:${C_RESET} ${C_GREEN}Managed${C_RESET} (GKE Autopilot)"
  else
    pool=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
      --location="$region" --project="$project_id" \
      --format="value(workloadIdentityConfig.workloadPool)" 2>/dev/null || echo "")
    if [ "$pool" = "${project_id}.svc.id.goog" ]; then
      echo -e "    • ${C_CYAN}Workload Identity Pool:${C_RESET} ${C_GREEN}Already enabled${C_RESET} ($pool)"
    else
      echo -e "    • ${C_CYAN}Workload Identity Pool:${C_RESET} ${C_YELLOW}Will enable${C_RESET} ${project_id}.svc.id.goog on control plane (non-revertible)"
    fi

    local legacy_pools=() legacy_pool
    while IFS= read -r legacy_pool; do
      [ -n "$legacy_pool" ] || continue
      legacy_pools+=("$legacy_pool")
    done < <(trap - ERR; gcloud container node-pools list --cluster="$cluster_name" \
        --location="$region" --project="$project_id" \
        --format="csv[no-heading](name,config.workloadMetadataConfig.mode)" 2>/dev/null \
      | awk -F',' '$2 != "GKE_METADATA" {print $1}' || true)

    if [ "${#legacy_pools[@]}" -eq 0 ]; then
      echo -e "    • ${C_CYAN}Node Pool Metadata:${C_RESET} ${C_GREEN}All node pools use GKE_METADATA${C_RESET}"
    else
      if is_truthy "${PARAM_MIGRATE_NODE_POOLS:-${MIGRATE_NODE_POOLS:-false}}"; then
        echo -e "    • ${C_CYAN}Node Pool Metadata Migration:${C_RESET} ${C_RED}Will migrate${C_RESET} '${legacy_pools[*]}' to GKE_METADATA (${C_RED}recreates nodes, restarts workloads${C_RESET})"
      else
        echo -e "    • ${C_CYAN}Node Pool Metadata Migration:${C_RESET} ${C_RED}Refused${C_RESET} for '${legacy_pools[*]}' (opt-in not provided; pass --migrate-node-pools; install will abort)"
      fi
    fi
  fi

  # 4. NetworkPolicy
  local cluster_info
  cluster_info=$(trap - ERR; gcloud container clusters describe "$cluster_name" \
    --location="$region" --project="$project_id" \
    --format="csv[no-heading](status,networkConfig.datapathProvider,networkPolicy.enabled)" 2>/dev/null || echo "")
  local status="" dp_provider="" legacy_np=""
  if [ -n "$cluster_info" ]; then
    IFS=',' read -r status dp_provider legacy_np <<< "$cluster_info" || true
  fi
  if [ -z "$status" ]; then
    echo -e "    • ${C_CYAN}NetworkPolicy Enforcement:${C_RESET} ${C_YELLOW}Skipped${C_RESET} (could not query cluster network policy state)"
  elif [ "$dp_provider" = "ADVANCED_DATAPATH" ]; then
    echo -e "    • ${C_CYAN}NetworkPolicy Enforcement:${C_RESET} ${C_GREEN}Built-in${C_RESET} (Dataplane V2)"
  elif [ "$legacy_np" = "True" ] || [ "$legacy_np" = "true" ]; then
    echo -e "    • ${C_CYAN}NetworkPolicy Enforcement:${C_RESET} ${C_GREEN}Already enabled${C_RESET} (legacy Calico addon)"
  else
    if is_truthy "${PARAM_ENABLE_NETWORK_POLICY:-${ENABLE_NETWORK_POLICY:-false}}"; then
      echo -e "    • ${C_CYAN}NetworkPolicy Enforcement:${C_RESET} ${C_YELLOW}Will enable${C_RESET} legacy Calico addon & enforcement (${C_YELLOW}may recreate nodes, restart workloads${C_RESET})"
    elif is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-false}}"; then
      echo -e "    • ${C_CYAN}NetworkPolicy Enforcement:${C_RESET} ${C_RED}Refused${C_RESET} (the web console requires NetworkPolicy enforcement; pass --enable-network-policy or --enable-web-console=false; install will abort)"
    elif is_truthy "${PARAM_ACCEPT_NO_NETWORK_POLICY:-${ACCEPT_NO_NETWORK_POLICY:-false}}"; then
      echo -e "    • ${C_CYAN}NetworkPolicy Enforcement:${C_RESET} ${C_YELLOW}Absent, accepted${C_RESET} (--accept-no-network-policy: cluster unchanged; ${C_YELLOW}every NetworkPolicy kube-agents ships is inert, the agent sandbox included${C_RESET}; recorded on the PlatformAgent)"
    else
      echo -e "    • ${C_CYAN}NetworkPolicy Enforcement:${C_RESET} ${C_RED}Refused${C_RESET} (opt-in not provided; pass --enable-network-policy or --accept-no-network-policy; install will abort)"
    fi
  fi

  # 5. gVisor pool
  if [ "$is_autopilot" != "True" ] && is_truthy "$enable_gvisor"; then
    echo -e "    • ${C_CYAN}gVisor Sandbox Node Pool:${C_RESET} ${C_YELLOW}Will create${C_RESET} 'gvisor-pool' (shape from sizing_profile and the gvisor_* inputs, small unless install.env sets their TF_VAR_ lines, see terraform/modules/gke-cluster/README.md; new billable capacity)"
  else
    echo -e "    • ${C_CYAN}gVisor Sandbox Node Pool:${C_RESET} None (not requested or native on Autopilot)"
  fi
}

# Neither google provider has a field for --managed-otel-scope, so it is set
# out-of-band after the apply. Best-effort by design: on a gcloud where the
# update surface lacks the flag, the install is
# still complete — only managed OpenTelemetry collection needs a manual step.
apply_managed_otel_scope() {
  local project_id="$1" cluster_name="$2" region="$3"
  if gcloud container clusters update "$cluster_name" --location "$region" --project "$project_id" \
    --managed-otel-scope=COLLECTION_AND_INSTRUMENTATION_COMPONENTS --quiet >/dev/null 2>&1; then
    print_success "Managed OpenTelemetry scope set on '$cluster_name'."
  else
    print_warning "Could not set --managed-otel-scope on '$cluster_name' (create-only on this gcloud?)."
    print_info "Set it manually if you want managed OTel collection: gcloud container clusters update $cluster_name --location $region --managed-otel-scope=COLLECTION_AND_INSTRUMENTATION_COMPONENTS"
    return 1
  fi
}

# Print the telemetry source the operator recorded on the PlatformAgent(s);
# nothing when there is no status yet or the read fails.
platform_agent_otlp_source() {
  local namespace="$1" context="$2"
  kubectl get platformagent -n "$namespace" --context "$context" \
    -o jsonpath="$OTLP_SOURCE_JSONPATH" 2>/dev/null || true
}

# Take the agent restart that the scope update causes now, inside the install,
# instead of minutes after it reports done.
#
# The scope is set after the apply, so the operator has already probed for a
# collector, found none, and started the agent with telemetry off. It keeps
# that answer for five minutes and re-probes a collector-less agent every
# fifteen (otelDiscoveryTTL, otelRediscoverAfter), so left alone it finds the
# new collector some time after this script has returned, rewrites the agent's
# environment and — the Deployment being Recreate — restarts the gateway under
# whatever is talking to it. A message sent in that window gets no reply.
#
# The cached answer lives in the operator's memory and nothing short of a
# restart clears it early, so: wait for the collector Service, restart the
# operator, and wait for the PlatformAgent to stop reporting no collector. The
# rollout checks that follow then wait out the one gateway restart. Only an
# agent that recorded "no collector" is touched; one with an explicit endpoint,
# or discovery off, has nothing to pick up. Best-effort like the scope update
# itself: every way this falls short leaves a working install that restarts
# its agent once later, and says so.
settle_managed_otel_discovery() {
  local namespace="$1" context="$2"
  local later="the operator picks the collector up within about 20 minutes and restarts the agent once when it does"

  local deadline=$((SECONDS + MANAGED_OTEL_COLLECTOR_TIMEOUT_SECS))
  while ! kubectl get service "$MANAGED_OTEL_COLLECTOR_SERVICE" -n "$MANAGED_OTEL_COLLECTOR_NAMESPACE" \
    --context "$context" >/dev/null 2>&1; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      print_warning "The managed OpenTelemetry collector did not appear within ${MANAGED_OTEL_COLLECTOR_TIMEOUT_SECS}s; ${later}."
      return 0
    fi
    sleep "$DEPLOYMENT_POLL_INTERVAL_SECS"
  done

  local otlp_source=""
  deadline=$((SECONDS + OTLP_SOURCE_READ_TIMEOUT_SECS))
  while :; do
    otlp_source="$(platform_agent_otlp_source "$namespace" "$context")"
    if [ -n "$otlp_source" ] || [ "$SECONDS" -ge "$deadline" ]; then
      break
    fi
    sleep "$DEPLOYMENT_POLL_INTERVAL_SECS"
  done
  if [ -z "$otlp_source" ]; then
    # Reads that kept failing, or an agent whose status the operator never
    # wrote. Either may hide a cached "no collector"; neither is evidence
    # enough to restart the operator.
    print_warning "Could not read the PlatformAgent's telemetry status; if the agent is running without a collector, ${later}."
    return 0
  fi
  case " $otlp_source " in
    *" $OTLP_SOURCE_NONE "*) ;;
    *) return 0 ;;
  esac

  print_info "Restarting the operator so the agent picks up the managed OpenTelemetry collector now..."
  if ! kubectl rollout restart "deployment/${KUBE_AGENTS_OPERATOR_DEPLOYMENT}" -n "$namespace" \
    --context "$context" >/dev/null 2>&1 ||
    ! wait_for_rollout "$KUBE_AGENTS_OPERATOR_DEPLOYMENT" "$namespace" "$ROLLOUT_TIMEOUT_SECS" "$context"; then
    print_warning "Could not restart the operator; ${later}."
    return 0
  fi

  deadline=$((SECONDS + OTEL_DISCOVERY_SETTLE_TIMEOUT_SECS))
  while :; do
    # An empty read is a failed one, not an answer: keep waiting.
    otlp_source="$(platform_agent_otlp_source "$namespace" "$context")"
    case " $otlp_source " in
      "  " | *" $OTLP_SOURCE_NONE "*) ;;
      *) break ;;
    esac
    if [ "$SECONDS" -ge "$deadline" ]; then
      print_warning "The operator did not record the collector within ${OTEL_DISCOVERY_SETTLE_TIMEOUT_SECS}s; ${later}."
      return 0
    fi
    sleep "$DEPLOYMENT_POLL_INTERVAL_SECS"
  done
  print_success "The agent is wired to the managed OpenTelemetry collector."
}

# One-shot import of the GitHub App private key into the minter's KMS signing
# key, via the Minty CLI. The PEM never enters Terraform state — that is why
# this is not a Terraform resource. Skipped when a key version is already
# ENABLED (the import happened on an earlier run), downgraded to printed
# instructions when no PEM is provided, and auto-installs Go if missing.
import_github_pem() {
  local project_id="$1" region="$2" cluster="${3:-}"
  [ -n "${GITOPS_ORG:-}" ] && [ -n "${GITOPS_REPO:-}" ] && [ -n "${GITHUB_APP_ID:-}" ] || return 0
  local pem_path="${GITHUB_PEM_PATH:-}"
  pem_path="$(expand_tilde_path "$pem_path")"
  local kms_location keyring="${KMS_KEYRING:-$DEFAULT_KMS_KEYRING}" key="${KMS_KEY:-$DEFAULT_KMS_KEY}"
  kms_location="$(derive_kms_location "$region")"

  local enabled_version
  enabled_version="$(kms_key_enabled_version "$key" "$keyring" "$kms_location" "$project_id")"
  if [ -n "$enabled_version" ]; then
    print_success "GitHub minter KMS key already has an ENABLED version ($enabled_version); skipping PEM import."
    return 0
  fi

  # Clone the tag (MINTY_CLI_GIT_TAG) and run the CLI from the tree:
  # `go run github.com/abcxyz/github-token-minter/cmd/minty@<tag>`
  # cannot work: the upstream go.mod declares the module without the /v2 suffix
  # its v2 tags require, so Go rejects the version with or without /v2 in the
  # path. Upstream guide: https://github.com/abcxyz/github-token-minter
  local import_cmd="git clone --depth 1 --branch ${MINTY_CLI_GIT_TAG} ${MINTY_CLI_REPO_URL} ${MINTY_CLI_MANUAL_CLONE_DIR} && cd ${MINTY_CLI_MANUAL_CLONE_DIR} && go run ./cmd/minty tools import-pk -project-id=${project_id} -location=${kms_location} -key-ring=${keyring} -key=${key} -private-key=@<path-to-pem>"
  if [ -z "$pem_path" ] || [ ! -f "$pem_path" ]; then
    print_warning "No GitHub App private key PEM available (GITHUB_PEM_PATH='${pem_path}')."
    print_info "The minter deployment stays unready until the key is imported: ${import_cmd}"
    return 0
  fi
  if ! command -v go >/dev/null 2>&1; then
    print_info "Go is required to build the Minty CLI for initial private key import into Cloud KMS."
    # Said before the attempt rather than after it. auto_install_tool ends in
    # `exit 1` when the tool is still missing afterwards, which is what every
    # host it has no package manager for gets -- and from inside that exit
    # there is nowhere left to say what to do instead. The run stops either
    # way: the minter is enabled in the generated configuration, so the
    # readiness gate after this import refuses the apply without a key. What
    # the operator loses is the recipe, and only on the path where they need
    # it most, so print it while there is still a stdout to print it to.
    print_info "If Go cannot be installed on this host, import the key by hand instead: ${import_cmd/<path-to-pem>/$pem_path}"
    auto_install_tool "go"
  fi
  # auto_install_tool judges success by `command -v`, which a Go far too old to
  # build the CLI answers just as well — and on Debian 12 and Ubuntu 22.04 that
  # is exactly what its `apt-get install golang-go` leaves behind. Checked here
  # rather than left to `go run`: that call is wrapped in `retry 6 5` below, so
  # a toolchain that cannot satisfy the CLI's go.mod costs six attempts and
  # then advises retrying the same command by hand.
  require_min_go_version || return 1
  # The ring and key normally come from Terraform, but this import runs
  # BEFORE the apply — the minter Deployment cannot pass readiness without an
  # imported key, and the composition's helm release waits on every
  # Deployment, so importing after the apply would wedge it. Ensure they
  # exist first, matching terraform/modules/github-minter exactly; adopt-kms
  # imports them into state at apply time, the same way it re-adopts them
  # after a destroy.
  print_info "Ensuring the minter's KMS keyring and import-only signing key exist..."
  gcloud services enable cloudkms.googleapis.com --project="$project_id"

  # Both creates keep their errors instead of discarding them. Re-running the
  # installer is the common case and "already exists" is the expected answer to
  # it, so the output is only surfaced when the resource is missing afterwards —
  # which is the check that actually matters. Discarding stderr outright is what
  # hid the bug below; tolerating one specific error would still have hidden a
  # permission denial, a disabled API or a quota refusal, all of which end the
  # same way: no key, and an import that fails against something that is not there.
  #
  # `trap - ERR` inside each substitution, for the reason spelled out at the
  # Workload Identity probe above: bash 3.2 runs the inherited ERR trap in the
  # subshell even though `|| true` handles the failure, so a re-run — where
  # "already exists" is the expected answer — would print two fatal-looking
  # abort banners and leave a FAILED install report behind mid-run.
  local kms_ring_err="" kms_key_err=""
  kms_ring_err="$(trap - ERR; retry_kms_create gcloud kms keyrings create "$keyring" --location="$kms_location" \
    --project="$project_id")" || true

  # --skip-initial-version-creation is required, not optional: KMS answers
  # `INVALID_ARGUMENT: Import-only keys must skip initial version creation` without
  # it. It matches skip_initial_version_creation in terraform/modules/github-minter,
  # which is where the key normally comes from.
  if grep -Eq "$KMS_API_PROPAGATION_PATTERN" <<<"$kms_ring_err"; then
    kms_key_err="skipped: keyring creation exhausted Cloud KMS API propagation retry budget"
  else
    # Labelled with this install as the composition's owner_labels would
    # label it (#3504): the apply's adoption step refuses an unlabelled key
    # it doesn't hold, and this one is about to be imported into this
    # install's state.
    local owner_labels=()
    [ -n "$cluster" ] && owner_labels=(--labels="kube-agents-cluster=${cluster},kube-agents-namespace=${NAMESPACE:-$DEFAULT_NAMESPACE}")
    kms_key_err="$(trap - ERR; retry_kms_create gcloud kms keys create "$key" --keyring="$keyring" --location="$kms_location" \
      --purpose=asymmetric-signing --default-algorithm=rsa-sign-pkcs1-2048-sha256 \
      --import-only --skip-initial-version-creation \
      --protection-level=software ${owner_labels[@]+"${owner_labels[@]}"} --project="$project_id")" || true
  fi

  # The assertion, not the create, is what makes a failure visible. Whatever went
  # wrong above, the import cannot work without this key, and saying so here names
  # the cause instead of leaving a confusing failure two steps later.
  local kms_describe_failed=0
  if grep -Eq "$KMS_API_PROPAGATION_PATTERN" <<<"$kms_ring_err" || \
     grep -Eq "$KMS_API_PROPAGATION_PATTERN" <<<"$kms_key_err"; then
    kms_describe_failed=1
  elif ! retry_kms_create gcloud kms keys describe "$key" --keyring="$keyring" --location="$kms_location" \
    --project="$project_id" >/dev/null; then
    kms_describe_failed=1
  fi
  if [ "$kms_describe_failed" -ne 0 ]; then
    # Deliberately says "could not be confirmed" rather than "does not exist":
    # describe also fails on an IAM denial for cloudkms.cryptoKeys.get or an API
    # blip, and asserting absence from that would be stating more than was
    # established. Whatever the cause, the import cannot safely proceed.
    print_warning "The minter's KMS signing key ${kms_location}/${keyring}/${key} could not be confirmed to exist."
    [ -n "$kms_ring_err" ] && print_info "Keyring create said: ${kms_ring_err}"
    [ -n "$kms_key_err" ] && print_info "Key create said: ${kms_key_err}"
    print_info "The PEM import needs the keyring and the key, so it is being skipped; the minter deployment stays unready until both exist."
    # Not the README's import recipe: that one presupposes the key and only covers
    # loading a PEM into it. What failed here is the creation, so print the two
    # commands that create it. --skip-initial-version-creation is the one that is
    # easy to lose and the one KMS refuses an import-only key without.
    print_info "Create them by hand with:"
    print_info "  gcloud kms keyrings create ${keyring} --location=${kms_location} --project=${project_id}"
    print_info "  gcloud kms keys create ${key} --keyring=${keyring} --location=${kms_location} --purpose=asymmetric-signing --default-algorithm=rsa-sign-pkcs1-2048-sha256 --import-only --skip-initial-version-creation --protection-level=software ${owner_labels[*]+${owner_labels[*]}} --project=${project_id}"
    print_info "Then import the PEM following: https://github.com/abcxyz/github-token-minter"
    return 0
  fi

  print_info "Importing the GitHub App private key into KMS via the Minty CLI..."
  local minty_dir pem_abs
  minty_dir="$(mktemp -d "${TMPDIR:-/tmp}/minty-XXXXXX")"
  pem_abs="$(realpath "$pem_path" 2>/dev/null || echo "$pem_path")"
  if git clone --quiet --depth 1 --branch "$MINTY_CLI_GIT_TAG" \
      "$MINTY_CLI_REPO_URL" "$minty_dir" &&
    (cd "$minty_dir" && retry 6 5 go run ./cmd/minty tools import-pk \
      -project-id="$project_id" -location="$kms_location" -key-ring="$keyring" -key="$key" \
      -private-key=@"$pem_abs"); then
    print_success "GitHub App private key imported into ${keyring}/${key}."
  else
    print_error "PEM import failed: Minty CLI could not import the private key into Cloud KMS (${keyring}/${key})."
    print_info "Retry manually: ${import_cmd/<path-to-pem>/$pem_path}"
    print_info "See https://github.com/abcxyz/github-token-minter for the upstream troubleshooting guide."
    rm -rf "$minty_dir"
    return 1
  fi
  rm -rf "$minty_dir"
}

# ─── Day-2 Control Panel Menu System (raspi-config style) ──────────────────────
run_menu_system() {
  # The control panel is inherently interactive: without a terminal its menu
  # loop would auto-select the first option forever instead of ever exiting.
  if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
    print_error "The Day-2 control panel requires an interactive terminal."
    print_info "Re-run './install.sh --menu' from a TTY, without -y/--non-interactive."
    exit 1
  fi

  local repo_dir
  repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  local helper_script="${repo_dir}/scripts/installer/installer_common.sh"

  if [ ! -f "$helper_script" ]; then
    print_error "Cannot find installer helpers at $helper_script."
    exit 1
  fi
  # shellcheck disable=SC1090
  source "$helper_script"
  # The run's private kubeconfig (isolate_kubeconfig) goes when the run does.
  trap remove_run_kubeconfig EXIT

  # install.env is already loaded at startup; re-apply it here so the panel
  # always opens on the operator's own input, whatever the sourced helpers
  # left in the environment.
  load_install_env "$INSTALL_ENV_FILE" || true
  # That reload unsets NAMESPACE on its way in, for the reason
  # bootstrap_install_env does -- so --agent-namespace, which main() applied
  # before dispatching here, has to be applied again or the panel opens on the
  # default namespace and its Save & Apply writes tfvars for that one.
  apply_agent_namespace_override
  # ...and the memory setting needs normalizing, because install.env spells it
  # MEMORY while the provisioner reads MEMORY_PROVIDER. Save & Apply generates
  # tfvars directly, without passing through the parameter block that resolves
  # this pair on install.sh's own run.
  normalize_memory_vars

  local project_id="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || echo "")}"
  local project_number=""
  local cluster_name="${CLUSTER_NAME:-$DEFAULT_CLUSTER_NAME}"
  local region="${REGION:-$DEFAULT_REGION}"
  local model_provider="${MODEL_PROVIDER:-$DEFAULT_MODEL_PROVIDER}"
  local model_default_name="${MODEL_DEFAULT_NAME:-$(default_model_for_provider "${MODEL_PROVIDER:-$DEFAULT_MODEL_PROVIDER}")}"
  local vertex_project_id="${VERTEX_PROJECT_ID:-$project_id}"
  local vertex_location="${VERTEX_LOCATION:-$DEFAULT_VERTEX_LOCATION}"
  local gemini_api_key="${GEMINI_API_KEY:-}"
  local openai_api_key="${OPENAI_API_KEY:-}"
  local anthropic_api_key="${ANTHROPIC_API_KEY:-}"
  local openai_compatible_api_base="${OPENAI_COMPATIBLE_API_BASE:-}"
  local openai_compatible_target_port="${OPENAI_COMPATIBLE_TARGET_PORT:-}"
  local openai_compatible_egress_cidrs="${OPENAI_COMPATIBLE_EGRESS_CIDRS:-}"
  local openai_compatible_ca_secret_name="${OPENAI_COMPATIBLE_CA_SECRET_NAME:-}"
  local openai_compatible_api_key="${OPENAI_COMPATIBLE_API_KEY:-}"
  local litellm_env_secret_name="${LITELLM_ENV_SECRET_NAME:-}"
  local google_chat_enabled="${GOOGLE_CHAT_ENABLED:-$DEFAULT_GOOGLE_CHAT_ENABLED}"
  local google_chat_home_channel="${GOOGLE_CHAT_HOME_CHANNEL:-}"
  local slack_enabled="${SLACK_ENABLED:-$DEFAULT_SLACK_ENABLED}"
  local allowed_users="${ALLOWED_USERS:-}"
  local chat_topic_name="${CHAT_TOPIC_NAME:-$DEFAULT_CHAT_TOPIC_NAME}"
  local chat_sub_name="${CHAT_SUB_NAME:-}"
  if [ "$google_chat_enabled" = "true" ]; then
    local state_sub="" state_rc=0
    state_sub="$(tf_state_chat_subscription_name "$project_id" "$cluster_name")" || state_rc=$?
    if [ "$state_rc" -eq "$TF_STATE_RC_UNREADABLE" ]; then
      print_warning "Could not determine if Google Chat Pub/Sub subscription is in Terraform state (see above); proceeding with configuration." >&2
    fi
    if [ -n "$state_sub" ]; then
      chat_sub_name="$state_sub"
    elif [ -z "$chat_sub_name" ] || [ "$chat_sub_name" = "$DEFAULT_CHAT_SUB_NAME" ]; then
      chat_sub_name="$(derive_chat_sub_name "$chat_topic_name")"
    fi
  fi
  local permission_set="${PLATFORM_AGENT_PERMISSION_SET:-$DEFAULT_PERMISSION_SET}"
  local custom_roles="${PLATFORM_AGENT_CUSTOM_ROLES:-}"
  # Not the fresh-install default. The control panel describes an install that
  # already exists and its Save & Apply re-applies what it displays, so an
  # install.env with no ENABLE_GVISOR has to read as what the cluster runs:
  # resolve_existing_install_gvisor asks it, the same reader the Terraform
  # variables use, so the panel and the apply cannot disagree. A default of
  # true would show "gVisor Sandbox" for an unsandboxed install and provision a
  # pool nobody asked for; a default of false showed a Standard install's pool
  # as off and destroyed it on the next apply.
  local enable_gvisor
  enable_gvisor="$(resolve_existing_install_gvisor "$project_id" "$cluster_name" "$region")"
  # DEFAULT_ENABLE_WEBUI is "false" and the paragraph above applies to it too:
  # the panel has to read as what an unconfigured install is running. Flipping
  # that default on would make this show a dashboard nobody deployed, so the
  # two have to be reconsidered together.
  local enable_webui="${HERMES_DASHBOARD_ENABLED:-$DEFAULT_ENABLE_WEBUI}"
  local enable_stockout_investigator="${ENABLE_STOCKOUT_INVESTIGATOR:-$DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR}"
  if is_truthy "$enable_stockout_investigator"; then
    enable_stockout_investigator="true"
  else
    enable_stockout_investigator="false"
  fi
  local github_org="${GITOPS_ORG:-${GITHUB_ORG:-}}"
  local github_repo="${GITOPS_REPO:-${GITHUB_REPO:-$DEFAULT_GITOPS_REPO}}"
  local github_app_id="${GITHUB_APP_ID:-}"
  local kms_keyring="${KMS_KEYRING:-}"
  local kms_key="${KMS_KEY:-}"
  local image_tag="${PARAM_IMAGE_TAG:-}"

  while true; do
    echo -e "\n${C_CYAN}${C_BOLD}"
    draw_separator
    echo "🛠️  Kubernetes Agentic Harness (kube-agents) Day-2 Control Panel"
    draw_separator
    echo -e "${C_RESET}"
    echo -e "${C_BOLD}Active Configuration State:${C_RESET}"
    echo -e "  • ${C_CYAN}GCP Project ID:${C_RESET} ${project_id:-Not Set}"
    echo -e "  • ${C_CYAN}GKE Cluster:${C_RESET} ${cluster_name:-Not Set} (${region:-$DEFAULT_REGION})"
    echo -e "  • ${C_CYAN}Hermes Web UI (Port 9119):${C_RESET} $([ "$enable_webui" = "true" ] && echo -e "${C_GREEN}ENABLED${C_RESET}" || echo -e "${C_YELLOW}DISABLED${C_RESET}")"
    echo -e "  • ${C_CYAN}Chat Integrations:${C_RESET} Google Chat: $([ "$google_chat_enabled" = "true" ] && echo -e "${C_GREEN}ON${C_RESET}" || echo "OFF"), Slack: $([ "$slack_enabled" = "true" ] && echo -e "${C_GREEN}ON${C_RESET}" || echo "OFF")"
    echo -e "  • ${C_CYAN}AI Model Provider:${C_RESET} ${model_provider} (${model_default_name})$([ "$model_provider" = "vertex_ai" ] && echo " @ ${vertex_project_id}/${vertex_location}" || echo "")$([ "$model_provider" = "openai_compatible" ] && echo " @ ${openai_compatible_api_base}" || echo "")$([ -n "$litellm_env_secret_name" ] && echo " (credentials Secret: ${litellm_env_secret_name})" || echo "")"
    echo -e "  • ${C_CYAN}Permission Boundary:${C_RESET} ${permission_set}"
    echo -e "  • ${C_CYAN}Runtime Isolation:${C_RESET} $([ "$enable_gvisor" = "true" ] && echo -e "${C_GREEN}gVisor Sandbox${C_RESET}" || echo "Standard")"
    echo -e "  • ${C_CYAN}GKE Stockout Investigator:${C_RESET} $([ "$enable_stockout_investigator" = "true" ] && echo -e "${C_GREEN}ENABLED${C_RESET}" || echo -e "${C_YELLOW}DISABLED${C_RESET}")"

    local menu_choice=""
    prompt_menu "Select configuration task:" \
      "🌐 Toggle Hermes Web UI (Port 9119 Dashboard)" \
      "💬 Manage Chat & Messaging Integrations (Google Chat / Slack)" \
      "🔑 Manage AI Model Provider & Credentials (Gemini / Vertex / OpenAI / OpenAI-compatible)" \
      "🛡️ Modify Security, Permission Boundaries & Stockout Investigator (gVisor / IAM / Alerts)" \
      "🗄️ Manage GitOps Repository & GitHub Auth (${DEFAULT_GITOPS_REPO})" \
      "🚀 Save & Apply Configuration Changes (~15s update)" \
      "🚪 Exit Control Panel" \
      menu_choice

    case "$menu_choice" in
      1)
        if [ "$enable_webui" = "true" ]; then
          enable_webui="false"
          print_success "Hermes Web UI disabled."
        else
          enable_webui="true"
          print_success "Hermes Web UI enabled!"
        fi
        ;;
      2)
        local c_opt=""
        prompt_menu "Select Chat Integration:" \
          "Google Chat (Pub/Sub Event Streaming)" \
          "Slack (Socket Mode App)" \
          "Disable All Chat Integrations" \
          c_opt
        case "$c_opt" in
          1)
            google_chat_enabled="true"
            local gchat_users_hint=""
            if [ -z "$allowed_users" ]; then
              gchat_users_hint="empty list"
            fi
            prompt_read "Allowed Google Chat User Emails (comma-separated, empty allows all users)" \
              allowed_users "$allowed_users" false "$gchat_users_hint"
            prompt_read "Google Chat Home Channel / Space ID (e.g. spaces/AAAA...; alerts and reports post there)" \
              google_chat_home_channel "$google_chat_home_channel"
            ;;
          2) slack_enabled="true" ;;
          3) google_chat_enabled="false"; slack_enabled="false" ;;
        esac
        ;;
      3)
        local m_opt=""
        prompt_menu "Select AI Model Provider:" \
          "Google Gemini ($(default_model_for_provider gemini))" \
          "Google Vertex AI / Model Garden (no API key — Workload Identity)" \
          "OpenAI ($(default_model_for_provider openai))" \
          "Anthropic ($(default_model_for_provider anthropic))" \
          "OpenAI-compatible server (vLLM, TGI, an internal gateway; you name the model)" \
          "SAP AI Core, or another LiteLLM provider (sap, azure, bedrock, ...; credentials in a Secret you create)" \
          m_opt
        case "$m_opt" in
          1)
            model_provider="gemini"
            model_default_name="$(default_model_for_provider gemini)"
            prompt_read "Gemini API Key" gemini_api_key "$gemini_api_key" true
            ;;
          2)
            model_provider="vertex_ai"
            prompt_read "Vertex AI Project ID" vertex_project_id "$vertex_project_id"
            prompt_read "Vertex AI Location" vertex_location "$vertex_location"
            prompt_read "Vertex Model ID (publisher model, e.g. $(default_model_for_provider vertex_ai))" model_default_name "${model_default_name:-$(default_model_for_provider vertex_ai)}"
            # Same notice main() prints on the first-install path: switching a
            # running install to Vertex through this panel lands on the global
            # endpoint too, and must not do so silently.
            if [ "$vertex_location" = "global" ]; then
              print_warning "The global endpoint gives no in-region ML processing guarantee. Set a region above if you have a data-residency requirement."
            fi
            ;;
          3)
            model_provider="openai"
            model_default_name="$(default_model_for_provider openai)"
            prompt_read "OpenAI API Key" openai_api_key "$openai_api_key" true
            ;;
          4)
            model_provider="anthropic"
            model_default_name="$(default_model_for_provider anthropic)"
            prompt_read "Anthropic API Key" anthropic_api_key "$anthropic_api_key" true
            ;;
          5)
            # A model pinned for another provider is not this server's, so the
            # prompt starts empty on a switch, as main() does.
            [ "$model_provider" = "openai_compatible" ] || model_default_name=""
            model_provider="openai_compatible"
            prompt_openai_compatible_settings model_default_name openai_compatible_api_base \
              openai_compatible_target_port openai_compatible_egress_cidrs \
              openai_compatible_api_key openai_compatible_ca_secret_name
            ;;
          6)
            # Back to the menu on an answer nobody can correct; the provider
            # is unchanged.
            prompt_litellm_env_secret_provider model_provider model_default_name litellm_env_secret_name || continue
            ;;
        esac
        ;;
      4)
        local p_opt=""
        prompt_menu "Select Security / Capability Option:" \
          "read-only — auditing and observability: read roles, no write to infrastructure (Default)" \
          "custom — exactly the roles you list, no built-in bundle" \
          "Toggle GKE Stockout Investigator (currently $([ "$enable_stockout_investigator" = "true" ] && echo "ENABLED" || echo "DISABLED"))" \
          p_opt
        case "$p_opt" in
          1) permission_set="read-only" ;;
          2)
            permission_set="custom"
            while true; do
              prompt_read "Custom GCP IAM Roles (space- or comma-separated)" custom_roles "$custom_roles"
              [ -n "$custom_roles" ] && break
              print_error "The custom permission set needs at least one role, e.g. roles/container.viewer."
            done
            warn_on_overreaching_custom_roles "$custom_roles"
            ;;
          3)
            if [ "$enable_stockout_investigator" = "true" ]; then
              enable_stockout_investigator="false"
              print_success "GKE Stockout Investigator disabled."
            else
              enable_stockout_investigator="true"
              print_success "GKE Stockout Investigator enabled!"
            fi
            ;;
        esac
        ;;
      5)
        if gitops_forge_uses_token "${GITOPS_FORGE:-github}"; then
          # This panel edits the GitHub coordinates only. Saving them on a
          # GitLab or Bitbucket install would leave GITOPS_REPO a GitHub name.
          print_info "This install's GitOps repository is on $(gitops_forge_label "${GITOPS_FORGE}"): $(gitops_repo_url)."
          print_info "Re-run ./install.sh to change it, or replace the token with:"
          print_info "  kubectl create secret generic ${GITLAB_TOKEN_SECRET:-$(default_gitops_token_secret "${GITOPS_FORGE}")} -n ${NAMESPACE:-$DEFAULT_NAMESPACE} --from-file=token=<path-to-token-file> --dry-run=client -o yaml | kubectl apply --server-side --force-conflicts -f -"
          continue
        fi
        # An organization, never a login: the minter resolves App installations
        # at /orgs/{org}/installation, so a personal account deploys cleanly and
        # then 404s every token request. The fresh-install interview settles
        # this with github_account_type; this panel does not verify it, so the
        # least it can do is stop suggesting the value that cannot work.
        prompt_read "GitHub Organization" github_org "$github_org"
        prompt_read "GitOps Repository Name" github_repo "$github_repo"
        ;;
      6)
        print_step "Saving & Re-applying Configuration State"
        resolve_effective_image_tag image_tag "$repo_dir" "$image_tag" || return 1
        validate_immutable_ref "$image_tag" || return 1
        verify_local_source_ref "$repo_dir" "$image_tag"
        export PARAM_PROJECT_ID="$project_id" PARAM_CLUSTER_NAME="$cluster_name" PARAM_REGION="$region"
        export PARAM_ENABLE_WEBUI="$enable_webui" PARAM_MODEL_PROVIDER="$model_provider"
        export PARAM_PERMISSION_SET="$permission_set" PARAM_ENABLE_GVISOR="$enable_gvisor"
        export GOOGLE_CHAT_ENABLED="$google_chat_enabled" SLACK_ENABLED="$slack_enabled"
        # The check main() makes at step 7, before anything is saved; back to
        # the menu on failure.
        validate_openai_compatible_inputs "$model_provider" "$model_default_name" "$openai_compatible_api_base" \
          "$openai_compatible_target_port" "$openai_compatible_egress_cidrs" "$openai_compatible_ca_secret_name" || continue
        validate_model_provider_inputs "$model_provider" "$model_default_name" || continue
        validate_litellm_env_secret_name "$litellm_env_secret_name" || continue
        # The chat screen's home channel, which the home-channel warning below
        # reads; save_env_var exports it again when it writes install.env.
        export GOOGLE_CHAT_HOME_CHANNEL="$google_chat_home_channel"
        # Before anything is saved: if Slack moves to the A2A gateway, the
        # settings it cannot use are refused (and again after the generator,
        # for a bot token it recovers from the live Secret).
        refuse_slack_gateway_settings_from_env || return 1
        warn_gateway_home_channel_unset_from_env
        # Kept until the check after the generator has passed, so that a
        # refusal there puts install.env back as it was.
        # The copy holds install.env's credentials, so it is 0600 under a
        # recognisable name, and an EXIT trap removes it if the arm dies
        # before either path below does (a generator failure exits through
        # on_error, and Ctrl-C exits too).
        local install_env_before=""
        if [ -f "$INSTALL_ENV_FILE" ]; then
          install_env_before="$(umask 077; mktemp "${TMPDIR:-/tmp}/kube-agents-install-env.XXXXXX")"
          # Armed before the write, so a failed write leaves no copy either.
          # shellcheck disable=SC2064 # expand now: the local is gone at exit.
          trap "rm -f $(printf '%q' "$install_env_before"); remove_run_kubeconfig" EXIT
          cat "$INSTALL_ENV_FILE" >"$install_env_before"
        fi

        # Into install.env, one key at a time, leaving the operator's comments
        # and ordering alone. This panel is the one place allowed to write
        # there: "Save & Apply" is an explicit instruction to record a change,
        # unlike install.sh silently regenerating an input.
        #
        # PROJECT_NUMBER, KMS_LOCATION and NO_CONFIRM are deliberately not
        # written. The first two are derived wherever they are used, and the third
        # describes an invocation rather than the install.
        # A non-numeric App ID the file already carries (one a pre-#3076 run
        # took from the App's name) is refused here too, before anything is
        # saved or applied.
        validate_github_app_id "$github_app_id" "GITHUB_APP_ID in ${INSTALL_ENV_FILE}" || return 1
        save_env_var PROJECT_ID "$project_id"
        save_env_var CLUSTER_NAME "$cluster_name"
        save_env_var REGION "$region"
        save_env_var MODEL_PROVIDER "$model_provider"
        save_env_var MODEL_DEFAULT_NAME "$model_default_name"
        save_env_var VERTEX_PROJECT_ID "$vertex_project_id"
        save_env_var VERTEX_LOCATION "$vertex_location"
        save_env_var VERTEX_MANAGE_SERVING_PROJECT "${VERTEX_MANAGE_SERVING_PROJECT:-$DEFAULT_VERTEX_MANAGE_SERVING_PROJECT}"
        save_secret_env_var GEMINI_API_KEY "$gemini_api_key"
        save_secret_env_var OPENAI_API_KEY "$openai_api_key"
        save_secret_env_var ANTHROPIC_API_KEY "$anthropic_api_key"
        if [ "$model_provider" = "openai_compatible" ]; then
          save_env_var OPENAI_COMPATIBLE_API_BASE "$openai_compatible_api_base"
          save_env_var OPENAI_COMPATIBLE_TARGET_PORT "$openai_compatible_target_port"
          save_env_var OPENAI_COMPATIBLE_EGRESS_CIDRS "$openai_compatible_egress_cidrs"
          save_env_var OPENAI_COMPATIBLE_CA_SECRET_NAME "$openai_compatible_ca_secret_name"
          save_secret_env_var OPENAI_COMPATIBLE_API_KEY "$openai_compatible_api_key"
        fi
        save_env_var LITELLM_ENV_SECRET_NAME "$litellm_env_secret_name"
        save_env_var ALLOWED_USERS "$allowed_users"
        save_env_var CHAT_PROJECT_ID "${CHAT_PROJECT_ID:-}"
        save_env_var CHAT_MANAGE_PROJECT "${CHAT_MANAGE_PROJECT:-$DEFAULT_CHAT_MANAGE_PROJECT}"
        save_env_var CHAT_TOPIC_NAME "$chat_topic_name"
        save_env_var CHAT_SUB_NAME "$chat_sub_name"
        save_env_var GOOGLE_CHAT_ENABLED "$google_chat_enabled"
        save_env_var GOOGLE_CHAT_HOME_CHANNEL "$google_chat_home_channel"
        save_env_var SLACK_ENABLED "$slack_enabled"
        save_env_var PLATFORM_AGENT_PERMISSION_SET "$permission_set"
        if [ "$permission_set" = "custom" ]; then
          save_env_var PLATFORM_AGENT_CUSTOM_ROLES "$custom_roles"
        fi
        save_env_var ENABLE_GVISOR "$enable_gvisor"
        save_env_var HERMES_DASHBOARD_ENABLED "$enable_webui"
        save_env_var ENABLE_STOCKOUT_INVESTIGATOR "${enable_stockout_investigator:-${ENABLE_STOCKOUT_INVESTIGATOR:-$DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR}}"
        save_env_var GITOPS_ORG "$github_org"
        save_env_var GITOPS_REPO "$github_repo"
        save_env_var GITHUB_APP_ID "$github_app_id"
        save_env_var KMS_KEYRING "$kms_keyring"
        save_env_var KMS_KEY "$kms_key"
        print_success "Updated configuration saved to: $INSTALL_ENV_FILE"

        # One engine for every kind of change: a full terraform apply
        # reconciles GCP resources and chart values alike, so a Vertex switch
        # lands its IAM, the gateway, and the agent in one pass. When nothing
        # GCP-side moved, the apply is a fast no-op around the Helm upgrade.
        #
        # No re-source: save_env_var exports as it writes, so the environment
        # write_tfvars_from_state reads is already current.
        #
        # KUBE_AGENTS_REQUIRE_MEMORY_ANSWER, because run_lifecycle_apply below
        # is a full apply. This panel is the front door most likely to reach the
        # generator with no memory answer at all -- normalize_memory_vars returns
        # immediately when install.env carries no MEMORY line, and --menu is
        # dispatched before the prerequisite check, so kubectl may not even be
        # usable -- and an operator reaches it to change a model provider, not to
        # decide the fate of a database.
        KUBE_AGENTS_REQUIRE_MEMORY_ANSWER=true \
          KUBE_AGENTS_REQUIRE_SECRET_ANSWER=true \
          write_tfvars_from_state "$(tf_compose_dir "$repo_dir")/terraform.tfvars" "$image_tag"
        # Again for a bot token the generator recovered from the live Secret.
        # The keys are saved by now, so a refusal restores install.env and
        # removes the tfvars that render the refused settings.
        if ! refuse_slack_gateway_settings_from_env; then
          if [ -n "$install_env_before" ]; then
            # A 0600 replacement (the .tmp is written under umask 077),
            # moved into place complete, as save_env_var writes it (on_error
            # removes a half-written .tmp), before the copy is let go.
            (umask 077; cat "$install_env_before" >"${INSTALL_ENV_FILE}.tmp")
            mv -f "${INSTALL_ENV_FILE}.tmp" "$INSTALL_ENV_FILE"
            trap remove_run_kubeconfig EXIT
            rm -f "$install_env_before"
            print_info "${INSTALL_ENV_FILE} is put back as it was before this Save & Apply."
          fi
          rm -f "$(tf_compose_dir "$repo_dir")/terraform.tfvars"
          return 1
        fi
        if [ -n "$install_env_before" ]; then
          rm -f "$install_env_before"
          trap remove_run_kubeconfig EXIT
        fi
        # A provider or minter switch is where a new fixed-name GSA is first
        # planned on an existing install, so the 409 check runs here too.
        check_service_account_ownership || exit 1
        # The menu edits no scope key, so the keys are the recorded ones; this
        # still refuses a re-apply over a scope the CR gained by hand since.
        # The menu establishes no kubeconfig context of its own, so fetch one
        # first, as main() does before its summary; the check refuses if the
        # fetch did not land.
        GKE_DNS_ENDPOINT_FLAG=""
        gke_dns_endpoint_flag "$cluster_name" "$REGION" "$PROJECT_ID" || true
        # shellcheck disable=SC2086
        gcloud container clusters get-credentials "$cluster_name" --location "$REGION" \
          --project "$PROJECT_ID" $GKE_DNS_ENDPOINT_FLAG >/dev/null 2>&1 || true
        isolate_kubeconfig || true
        refuse_apply_over_undeclared_scope "${NAMESPACE:-$DEFAULT_NAMESPACE}" || exit 1
        # A live GitHub minter this render would destroy (#3075), or a GitOps
        # repository it would drop beside a minter this install did not make.
        refuse_apply_dropping_live_gitops "${NAMESPACE:-$DEFAULT_NAMESPACE}" "$INSTALL_ENV_FILE" || exit 1
        check_scope_container_access || exit 1
        check_scope_export_sink_access || exit 1
        enable_scope_selector_apis "$PROJECT_ID"
        apply_crd_upgrades "$repo_dir"
        print_info "Re-applying the install to GKE cluster '$cluster_name' (terraform apply)..."
        run_lifecycle_apply "$repo_dir" "/tmp/kube-agents-apply-$(date -u +%Y%m%dT%H%M%SZ).log"
        print_success "Configuration applied!"
        # The DM link in the Google Chat checklist is this project's number,
        # read here rather than inherited: install.env never records it.
        if is_truthy "$google_chat_enabled"; then
          local menu_chat_project="${CHAT_PROJECT_ID:-$project_id}"
          project_number="$(gcloud projects describe "$menu_chat_project" --format="value(projectNumber)" 2>/dev/null || echo "")"
        fi
        PROJECT_NUMBER="$project_number" CHAT_PROJECT_NUMBER="$project_number" print_chat_setup_checklists
        if [ "$CHAT_SETUP_CHECKLIST_PRINTED" = "true" ]; then
          # Unlike main(), this apply does not wait for a rollout, and the menu
          # redrawn below would push the checklist off screen. The A2A gateway
          # answers every enabled platform.
          local menu_listeners="" menu_deployment
          if google_chat_moves_to_a2a_gateway "$google_chat_enabled" ||
            slack_moves_to_a2a_gateway "$slack_enabled"; then
            menu_listeners="$PLATFORM_AGENT_A2A_GATEWAY_DEPLOYMENT"
          fi
          if { is_truthy "$google_chat_enabled" && ! google_chat_moves_to_a2a_gateway "$google_chat_enabled"; } ||
            { is_truthy "$slack_enabled" && ! slack_moves_to_a2a_gateway "$slack_enabled"; }; then
            menu_listeners="${menu_listeners} ${PLATFORM_AGENT_DEPLOYMENT}"
          fi
          echo ""
          for menu_deployment in $menu_listeners; do
            print_info "Before the first chat message, wait for the rollout: kubectl rollout status deployment/${menu_deployment} -n ${NAMESPACE:-$DEFAULT_NAMESPACE} --context $(gke_context_name)"
          done
          # shellcheck disable=SC2034  # the answer is not read
          local menu_ack=""
          prompt_read "Press Enter to return to the control panel" menu_ack "" || true
        fi
        ;;
      7)
        print_info "Exiting Control Panel."
        break
        ;;
    esac
  done
}

# ─── Main Installer Procedure ──────────────────────────────────────────────────
# The Slack token guard. Placed after write_tfvars_from_state rather than in the
# chat step that asks for Slack, because that generator's Secret-recovery loop is
# what can still supply the tokens: it reads them off the live
# '${PLATFORM_AGENT_SECRET}' Secret whenever kubectl's context is this cluster,
# which covers both PERSIST_SECRETS_ON_DISK=false (their only home by design) and
# a fresh clone adopting an existing install. A copy in the chat step would
# refuse those runs before the thing that answers them had run, and it would buy
# nothing: this still lands before the apply, and before it nothing has been
# provisioned.
#
# Runs on the exported SLACK_* the generator leaves behind, so a re-run that
# recovers both tokens proceeds and one that recovers neither stops rather than
# reaching a CrashLooping relay. This applies to interactive and unattended
# runs alike: if the tokens are still missing after the interview and Secret
# recovery, proceeding would CrashLoop the relay.
require_slack_tokens_after_recovery() {
  is_truthy "${SLACK_ENABLED:-}" || return 0
  local slack_missing=""
  [ -n "${SLACK_BOT_TOKEN:-}" ] || slack_missing="${slack_missing} --slack-bot-token (SLACK_BOT_TOKEN)"
  [ -n "${SLACK_APP_TOKEN:-}" ] || slack_missing="${slack_missing} --slack-app-token (SLACK_APP_TOKEN)"
  if [ -n "$slack_missing" ]; then
    print_error "--enable-slack needs a bot token and an app token. Missing:${slack_missing}."
    print_info "They are not in ${INSTALL_ENV_FILE} (PERSIST_SECRETS_ON_DISK=false keeps them out) and the live '${PLATFORM_AGENT_SECRET}' Secret does not carry them either. Pass them as flags, answer both prompts on an interactive run, or drop --enable-slack."
    exit 1
  fi
}

# The namespace the run installs into, once parse_args has had its say.
#
# bootstrap_install_env cleared NAMESPACE before install.env was read so that an
# inherited variable could not redirect the install; a flag is a
# deliberate act, so it is allowed back in here. PARAM_AGENT_NAMESPACE empty
# leaves the variable unset and every reader falls back to DEFAULT_NAMESPACE,
# exactly as before.
#
# A function rather than three lines inside main(), for two reasons: the menu
# path reloads install.env and so has to re-apply it, and a test can only pin an
# export it is able to call -- one that re-implements these lines passes just as
# well after they are deleted.
apply_agent_namespace_override() {
  if [ -n "${PARAM_AGENT_NAMESPACE:-}" ]; then
    export NAMESPACE="$PARAM_AGENT_NAMESPACE"
  fi
}

# Prompt whether to enable the GKE Stockout Investigator AgentPlugin during
# interactive installs. Skips under --non-interactive, without a controlling
# TTY, or when --enable-stockout-investigator / --enable-stockout was already
# passed on the CLI. Defaults to yes when an enabled Google Chat or Slack
# home channel is configured (or follows the loaded install.env / environment
# setting when already set), and no otherwise.
prompt_stockout_investigator() {
  local google_chat_on="${1:-false}"
  local google_chat_home="${2:-}"
  local slack_on="${3:-false}"
  local slack_home="${4:-}"
  local project_name="${5:-}"

  if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
    return 0
  fi
  if [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED:-false}" = "true" ]; then
    return 0
  fi

  local has_home_channel="false"
  if { [ "$google_chat_on" = "true" ] && [ -n "$(trim_go_space "$google_chat_home")" ]; } ||
    { [ "$slack_on" = "true" ] && [ -n "$(trim_go_space "$slack_home")" ]; }; then
    has_home_channel="true"
  fi

  local default_yes="false"
  if [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_SET:-false}" = "true" ]; then
    if is_truthy "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR:-false}"; then
      default_yes="true"
    fi
  elif [ "$has_home_channel" = "true" ]; then
    default_yes="true"
  fi

  print_info "$STOCKOUT_INVESTIGATOR_PROMPT_DESC"
  print_info "Provisioning enables the Pub/Sub platform adapter and creates a Cloud Logging sink, Pub/Sub topic, and pull subscription${project_name:+ in ${project_name}}."
  if [ "$has_home_channel" != "true" ] && [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_SET:-false}" != "true" ]; then
    print_info "$STOCKOUT_INVESTIGATOR_NO_HOME_CHANNEL_NOTE"
  fi

  local prompt_suffix="(y/N)" default_letter="n"
  if [ "$default_yes" = "true" ]; then
    prompt_suffix="(Y/n)"
    default_letter="y"
  fi

  local stockout_choice="" normalized_choice=""
  while true; do
    prompt_read "${STOCKOUT_INVESTIGATOR_PROMPT_LABEL} ${prompt_suffix}" stockout_choice "$default_letter"
    normalized_choice="$(printf '%s' "$stockout_choice" | tr '[:upper:]' '[:lower:]')"
    case "$normalized_choice" in
      y | yes)
        if [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_SET:-false}" != "true" ] || [ "$default_yes" != "true" ]; then
          PARAM_ENABLE_STOCKOUT_INVESTIGATOR="true"
        fi
        PARAM_ENABLE_STOCKOUT_INVESTIGATOR_INTERACTIVE="true"
        break
        ;;
      n | no)
        if [ "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_SET:-false}" != "true" ] || [ "$default_yes" != "false" ]; then
          PARAM_ENABLE_STOCKOUT_INVESTIGATOR="false"
        fi
        PARAM_ENABLE_STOCKOUT_INVESTIGATOR_INTERACTIVE="true"
        break
        ;;
      *)
        print_error "Please enter y or n."
        ;;
    esac
  done
}

main() {
  parse_args "$@"
  apply_agent_namespace_override
  if [ "$PARAM_DRY_RUN" = "true" ] && [ "$PARAM_GENERATE_ONLY" = "true" ]; then
    print_error "--dry-run and --generate-only are different modes and cannot be combined."
    return 2
  fi
  print_banner

  if [ "${PARAM_MENU_MODE:-false}" = "true" ]; then
    # The menu reloads install.env and reads the scope keys, and the scoped
    # service account pool's switch and cap, from it alone; a flag here would
    # be validated and then dropped without a word.
    if [ "$SCOPE_FLAG_PASSED" = "true" ]; then
      print_error "--menu takes no --scope-* flag, --scoped-sa-pool-enabled or --scoped-sa-pool-max-accounts: it edits install.env in place and reads the scope keys and the pool keys from there."
      print_info "Set SCOPE_PROJECTS, SCOPE_FOLDERS, SCOPE_ORGANIZATIONS, SCOPE_SHARED_VPC_HOSTS, SCOPE_METRICS_SCOPES, SCOPE_MAX_PROJECTS, SCOPE_EXCLUDE_PROJECTS, SCOPE_EXCLUDE_CLUSTERS, SCOPED_SA_POOL_ENABLED or SCOPED_SA_POOL_MAX_ACCOUNTS in install.env, or pass the flag to a plain install.sh run."
      exit 1
    fi
    # The chat flags likewise: the menu applies the keys install.env records
    # and edits them on its own screens, so a flag here would be dropped.
    if [ -n "$INSTALL_ENV_FLAGS_TYPED" ]; then
      print_error "--menu takes no chat flag (--enable-slack, --enable-google-chat, --slack-*, --google-chat-allowed-users, --google-chat-home-channel, --google-chat-home-channel-policy, --google-chat-mode, --chat-topic-name): it applies the chat keys install.env records."
      print_info "The menu's chat screen turns Google Chat on or off and edits its allowlist and home channel; set the other keys in install.env (to turn Slack on, SLACK_ENABLED=true, with the tokens on a plain install.sh run), or pass the flags to a plain install.sh run."
      exit 1
    fi
    if is_truthy "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR_PASSED:-false}"; then
      print_error "--menu takes no --enable-stockout-investigator: toggle GKE Stockout Investigator inside the menu (Option 4 -> Option 3), or pass the flag to a plain install.sh run."
      exit 1
    fi
    if [ "${PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED:-false}" = "true" ]; then
      print_error "--menu takes no --sizing-profile: edit PLATFORM_AGENT_SIZING_PROFILE in install.env or pass --sizing-profile to a plain install.sh or upgrade.sh run."
      exit 1
    fi
    run_menu_system
    print_gateway_home_channel_unset_summary
    exit 0
  fi

  # 1. Environment Detection (Google Cloud Shell vs Linux/macOS Terminal)
  local is_cloud_shell="false"
  if [ "${CLOUD_SHELL:-false}" = "true" ] || [ -n "${DEVSHELL_PROJECT_ID:-}" ]; then
    is_cloud_shell="true"
    print_success "Environment Detected: ${C_BOLD}Google Cloud Shell${C_RESET} ☁️"
  else
    print_info "Environment Detected: ${C_BOLD}Standard Workstation / Linux Terminal${C_RESET} 💻"
  fi

  if [ "$PARAM_NON_INTERACTIVE" = "true" ]; then
    print_info "Execution Mode: ${C_BOLD}Non-Interactive / AI Agent Automated Mode${C_RESET} 🤖"
    export CLOUDSDK_CORE_DISABLE_PROMPTS="1"
  fi
  if [ "$PARAM_GENERATE_ONLY" = "true" ]; then
    print_info "Execution Mode: ${C_BOLD}Generate-Only Mode (stopping before apply)${C_RESET} 📄"
  fi

  local image_tag=""
  resolve_effective_image_tag image_tag "." "${PARAM_IMAGE_TAG:-}" || exit 1
  validate_immutable_ref "$image_tag" || exit 1

  # Local-only checks on the GitHub App private key path. The other half of this
  # decision — that a missing .pem is harmless once the signing key holds an
  # ENABLED version, which is the state this installer's own documentation tells
  # the operator to leave behind — cannot be made here. kms_key_enabled_version
  # and derive_kms_location arrive with installer_common.sh at step 2, the
  # keyring and key defaults with resolve_shared_defaults beside it, and the
  # lookup itself needs an authenticated gcloud and a resolved project and
  # region, none of which exist this early. It runs at step 8 instead, beside
  # the only consumer.
  #
  # Nor is the path expanded here: expand_tilde_path is in installer_common.sh,
  # which is not sourced yet either. So a `~/...` value does not match -e below,
  # falls through this block untouched, and is expanded and judged at step 8.
  # That costs nothing in practice — a ~ typed on the command line is expanded
  # by the operator's own shell before install.sh sees it, so what reaches here
  # is a quoted flag value or a path out of install.env.
  #
  # What is left is what the filesystem alone can answer about an already-usable
  # path. A path that exists but is not a readable regular file is a typo or a
  # permission problem rather than a deleted key, and no KMS state makes it
  # right, so it is worth catching before the installer does any work. A path
  # that is simply absent is not decided here.
  if [ -n "$PARAM_GITHUB_PEM_PATH" ]; then
    if [ -e "$PARAM_GITHUB_PEM_PATH" ]; then
      if [ ! -f "$PARAM_GITHUB_PEM_PATH" ]; then
        print_error "GitHub App private key PEM path is not a regular file: '${PARAM_GITHUB_PEM_PATH}'."
        exit 1
      fi
      if [ ! -r "$PARAM_GITHUB_PEM_PATH" ]; then
        print_error "GitHub App private key PEM file is not readable: '${PARAM_GITHUB_PEM_PATH}'."
        exit 1
      fi
    fi
  fi

  # The GitOps forge's inputs need nothing but themselves, so they are judged
  # before any work: a GitLab install handed a GitHub App, a bad host, an
  # unreadable token source or an empty token file stops here, not after the
  # cluster is built.
  validate_gitops_forge_flags || exit 1

  # 2. Prerequisite CLI Tools Check & Auto-Installation
  print_step "1. Checking Prerequisites & Installing Missing Tools"
  # terraform is the install engine (terraform/examples/full-install through
  # lifecycle.sh); kubectl is used by lifecycle.sh and the health checks; helm
  # serves upgrade.sh's fast path; jq and gh remain for the surrounding
  # tooling; gke-gcloud-auth-plugin allows kubectl to authenticate to GKE.
  # Everything is checked up front rather than discovered halfway through with
  # the cluster already created.
  for tool in git gcloud kubectl gh helm jq terraform gke-gcloud-auth-plugin python3; do
    if command -v "$tool" >/dev/null 2>&1; then
      print_success "Found CLI tool: $tool"
    else
      auto_install_tool "$tool"
    fi
  done
  if [ "$MIN_VERSIONS_LOADED" = "true" ]; then
    require_min_gcloud_version || exit 1
    require_min_terraform_version || exit 1
  fi

  # 3. Provisioning Sources & Shared Defaults
  print_step "2. Setting up Workspace Repository"
  local repo_dir=""
  acquire_source_repo repo_dir "$image_tag"
  source_provisioning_helpers "$repo_dir"
  if [ "$MIN_VERSIONS_LOADED" != "true" ]; then
    require_min_gcloud_version || exit 1
    require_min_terraform_version || exit 1
    MIN_VERSIONS_LOADED="true"
  fi
  resolve_shared_defaults
  # An install.env that still assigns PLATFORM_AGENT_MODE is told once that
  # the key is not read; bootstrap_install_env unset the value already.
  note_ignored_platform_agent_mode_key "${INSTALL_ENV_FILE:-}"
  # A GitHub App ID that is a name rather than the App's number (#3076), from
  # the flag or install.env, before the interview and any --dry-run preview.
  validate_github_app_id "${PARAM_GITHUB_APP_ID:-}" \
    "$([ "${PARAM_GITHUB_APP_ID_FROM_FLAG:-false}" = "true" ] && echo "--github-app-id" || echo "GITHUB_APP_ID in ${INSTALL_ENV_FILE:-install.env}")" || exit 1
  # SLACK_HOME_CHANNEL_POLICY, from the flag or install.env, before the file
  # check below: a flag outside the enum would otherwise be refused as a
  # disagreement with the file, with a remedy that records a value the
  # generator and the CRD refuse. The generator checks again on every route.
  # The remedy names the flag only when this run typed it (note_install_env_flag):
  # a flag cannot correct a value the file carries, the file check below would
  # refuse the disagreement, so that value is sent back to the file.
  require_slack_home_channel_policy "${PARAM_SLACK_HOME_CHANNEL_POLICY:-}" \
    "$([[ $'\n'"$INSTALL_ENV_FLAGS_TYPED" == *$'\n'"SLACK_HOME_CHANNEL_POLICY|"* ]] && echo "flags" || echo "")" || exit 1
  # GOOGLE_CHAT_HOME_CHANNEL_POLICY, on the same terms.
  require_google_chat_home_channel_policy "${PARAM_GOOGLE_CHAT_HOME_CHANNEL_POLICY:-}" \
    "$([[ $'\n'"$INSTALL_ENV_FLAGS_TYPED" == *$'\n'"GOOGLE_CHAT_HOME_CHANNEL_POLICY|"* ]] && echo "flags" || echo "")" || exit 1
  _install_is_valid_sizing_profile() {
    local val="${1:-}" item
    if declare -F is_valid_platform_agent_sizing_profile >/dev/null; then
      is_valid_platform_agent_sizing_profile "$val"
      return $?
    fi
    for item in $INSTALL_SIZING_PROFILE_VALUES; do
      [ "$val" = "$item" ] && return 0
    done
    return 1
  }
  local default_sizing_profile="${DEFAULT_PLATFORM_AGENT_SIZING_PROFILE:-$INSTALL_SIZING_PROFILE_DEFAULT}"
  if [ -n "${PARAM_PLATFORM_AGENT_SIZING_PROFILE:-}" ] && ! _install_is_valid_sizing_profile "$PARAM_PLATFORM_AGENT_SIZING_PROFILE"; then
    if [ "${PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED:-false}" = "true" ]; then
      print_error "--sizing-profile='${PARAM_PLATFORM_AGENT_SIZING_PROFILE}' is not valid; use ${INSTALL_SIZING_PROFILE_CHOICES}."
    else
      print_error "PLATFORM_AGENT_SIZING_PROFILE='${PARAM_PLATFORM_AGENT_SIZING_PROFILE}' is not valid; use ${INSTALL_SIZING_PROFILE_CHOICES} (or empty for '${default_sizing_profile}')."
    fi
    exit 1
  fi
  if [ "${PARAM_PLATFORM_AGENT_SIZING_PROFILE_PASSED:-false}" = "true" ] && [ -n "${INSTALL_ENV_FILE:-}" ] && [ -f "$INSTALL_ENV_FILE" ]; then
    local recorded_sizing_profile=""
    if install_env_records_key "$INSTALL_ENV_FILE" PLATFORM_AGENT_SIZING_PROFILE; then
      recorded_sizing_profile="$(recorded_install_env_value "$INSTALL_ENV_FILE" PLATFORM_AGENT_SIZING_PROFILE)"
      if [ "${recorded_sizing_profile:-$default_sizing_profile}" != "$PARAM_PLATFORM_AGENT_SIZING_PROFILE" ]; then
        print_warning "--sizing-profile='${PARAM_PLATFORM_AGENT_SIZING_PROFILE}' overrides PLATFORM_AGENT_SIZING_PROFILE='${recorded_sizing_profile:-$default_sizing_profile}' in ${INSTALL_ENV_FILE} for this run only."
        print_info "Update PLATFORM_AGENT_SIZING_PROFILE=${PARAM_PLATFORM_AGENT_SIZING_PROFILE} in ${INSTALL_ENV_FILE} so future upgrade.sh runs keep it."
      fi
    elif [ -n "$PARAM_PLATFORM_AGENT_SIZING_PROFILE" ] && [ "$PARAM_PLATFORM_AGENT_SIZING_PROFILE" != "$default_sizing_profile" ]; then
      print_warning "--sizing-profile='${PARAM_PLATFORM_AGENT_SIZING_PROFILE}' applies for this run only (${INSTALL_ENV_FILE} has no PLATFORM_AGENT_SIZING_PROFILE, so future upgrades default to '${default_sizing_profile}')."
    fi
  fi
  # The chat flags against an existing install.env, as soon as
  # is_truthy and the defaults are loaded: a flag that disagrees with the file
  # stops the run here, before the interview and long before anything is
  # applied.
  check_flags_against_install_env || exit 1

  # 3. Google Cloud Authentication Check
  print_step "3. Verifying Google Cloud Authentication"
  local active_account=""
  active_account=$(gcloud config get-value account 2>/dev/null || echo "")

  if [ -z "$active_account" ] || ! gcloud auth print-access-token >/dev/null 2>&1; then
    if [ "$PARAM_NON_INTERACTIVE" = "true" ]; then
      print_error "gcloud CLI is not authenticated and non-interactive mode is enabled."
      print_info "Please run 'gcloud auth login' before executing the installer."
      exit 1
    fi
    print_warning "gcloud CLI is not authenticated."
    print_info "Launching Google Cloud authentication..."
    gcloud auth login </dev/tty >/dev/tty
    gcloud auth application-default login </dev/tty >/dev/tty
    active_account=$(gcloud config get-value account 2>/dev/null || echo "")
  fi
  print_success "Authenticated as: ${C_BOLD}${active_account:-Google Cloud User}${C_RESET}"

  # 4. GCP Project Target Configuration
  print_step "4. Google Cloud Target Configuration"
  local active_proj=""
  if [ "$is_cloud_shell" = "true" ] && [ -n "${DEVSHELL_PROJECT_ID:-}" ]; then
    active_proj="${DEVSHELL_PROJECT_ID}"
  else
    active_proj=$(gcloud config get-value project 2>/dev/null || echo "")
  fi

  local project_id=""
  if [ -n "$PARAM_PROJECT_ID" ]; then
    project_id="$PARAM_PROJECT_ID"
  elif [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
    prompt_read "Target GCP Project ID" project_id "$active_proj"
  else
    select_gcp_project project_id "$active_proj"
  fi

  if [ -z "$project_id" ]; then
    print_error "No GCP project selected. Re-run with --gcp-project-id=<project-id>."
    exit 1
  fi

  if [ "$PARAM_DRY_RUN" = "true" ]; then
    print_info "Dry-run: leaving the active gcloud project unchanged (target: ${project_id})."
  elif ! gcloud config set project "$project_id" >/dev/null; then
    print_error "Unable to select GCP project '$project_id'. Verify the project ID and your access."
    exit 1
  fi
  print_success "Selected Project ID: ${C_BOLD}${project_id}${C_RESET}"

  # Auto-resolve Project Number
  local project_number=""
  project_number=$(gcloud projects describe "$project_id" --format="value(projectNumber)" 2>/dev/null || echo "")
  if [ -z "$project_number" ]; then
    print_error "Unable to resolve the project number for '$project_id'. Verify the project ID and your access."
    exit 1
  fi
  print_success "Resolved Project Number: ${C_BOLD}${project_number}${C_RESET}"

  # Region Selection
  local active_region=""
  active_region=$(gcloud config get-value compute/region 2>/dev/null || echo "")
  local region="${PARAM_REGION:-}"
  if [ -z "$region" ]; then
    prompt_read "Target GCP Region" region "${active_region:-$DEFAULT_REGION}"
  fi

  # Checked here as well as after the menu below so a bad --gke-cluster-mode fails
  # before the rest of the interview, not after it.
  local cluster_mode="${PARAM_CLUSTER_MODE:-}"
  [ -z "$cluster_mode" ] || require_creatable_cluster_mode "$cluster_mode" "$region"

  # 5. GKE Cluster Selection & Provisioning Strategy
  print_step "5. GKE Cluster Topology & Capacity Setup"
  local cluster_choice=""
  if [ "$PARAM_NON_INTERACTIVE" = "true" ] || [ -n "$PARAM_CLUSTER_NAME" ]; then
    if [ -n "$PARAM_CLUSTER_NAME" ]; then
      cluster_choice="2"
    else
      cluster_choice="1"
    fi
  else
    prompt_menu "How would you like to handle the GKE Cluster?" \
      "Provision a NEW GKE Cluster from scratch (Recommended)" \
      "Use an EXISTING GKE Cluster" \
      cluster_choice
  fi

  local cluster_name="${PARAM_CLUSTER_NAME:-}"
  # Set on the branches where the user has demonstrably asked for a cluster
  # that does not exist yet, which is the only case --gke-cluster-mode decides.
  # Picking one out of the discovered list, or naming one with --gke-cluster-name,
  # does not qualify: the generator probes those and the live shape wins.
  local ask_cluster_shape="false"
  if [ "$cluster_choice" = "1" ]; then
    if [ -z "$cluster_name" ]; then
      prompt_read "New GKE Cluster Name" cluster_name "$DEFAULT_CLUSTER_NAME"
    fi
    ask_cluster_shape="true"
  else
    if [ -n "$PARAM_CLUSTER_NAME" ]; then
      cluster_name="$PARAM_CLUSTER_NAME"
    else
      # Auto-discover existing clusters
      print_info "Querying existing GKE clusters in project '$project_id'..."
      local cluster_lines=""
      cluster_lines=$(gcloud container clusters list --project="$project_id" --format="value(name,location)" 2>/dev/null || echo "")

      if [ -n "$cluster_lines" ]; then
        local cluster_opts=()
        local cluster_names=()
        local cluster_locations=()
        while IFS=$'\t' read -r c_name c_loc; do
          if [ -n "$c_name" ]; then
            cluster_names+=("$c_name")
            cluster_locations+=("$c_loc")
            cluster_opts+=("$c_name (location: $c_loc)")
          fi
        done <<< "$cluster_lines"
        cluster_opts+=("Type an unlisted cluster name manually")

        local c_choice=""
        prompt_menu "Select existing GKE cluster:" "${cluster_opts[@]}" c_choice
        if [ "$c_choice" -le "${#cluster_names[@]}" ]; then
          cluster_name="${cluster_names[$((c_choice-1))]}"
          region="${cluster_locations[$((c_choice-1))]}"
          print_success "Using discovered cluster location: ${C_BOLD}${region}${C_RESET}"
        else
          prompt_read "Existing GKE Cluster Name" cluster_name "$DEFAULT_CLUSTER_NAME"
          # A name the project's own cluster list did not offer, so it very
          # likely does not exist and this run creates it.
          ask_cluster_shape="true"
        fi
      else
        print_warning "No existing GKE clusters found in project '$project_id'."
        prompt_read "Existing GKE Cluster Name" cluster_name "$DEFAULT_CLUSTER_NAME"
        # Nothing to adopt in this project, so whatever is named here is about
        # to be created.
        ask_cluster_shape="true"
      fi
    fi
  fi
  # Only when --gke-cluster-mode said nothing: a flag the caller passed is an
  # answer already, and re-asking would let a mis-keyed menu choice override
  # it.
  #
  # The order comes from resolve_creatable_cluster_mode rather than being
  # hardcoded, because prompt_menu's enter default is option 1. A fixed
  # Autopilot-first order makes pressing enter an *explicit* autopilot
  # request, which the resolver is then right to refuse to demote — so a
  # zonal interactive install would abort here rather than build Standard.
  # Deriving the order
  # keeps the "(Default)" label, the enter key and the resolver saying the
  # same thing at both kinds of location.
  if [ -z "$cluster_mode" ] && [ "$ask_cluster_shape" = "true" ] &&
    [ "$PARAM_NON_INTERACTIVE" != "true" ]; then
    local mode_choice="" menu_default=""
    local autopilot_option="Autopilot — Google manages the nodes and you pay per Pod; regional only, and gVisor comes from its built-in RuntimeClass"
    local standard_option="Standard — you size and pay for the node pool; carries the GKE Sandbox pool for --enable-gvisor, and is the only shape that can be zonal"
    menu_default="$(resolve_creatable_cluster_mode "" "$region")"
    if [ "$menu_default" = "autopilot" ]; then
      prompt_menu "Which shape should the GKE cluster be, if this run creates it?" \
        "${autopilot_option} (Default)" \
        "${standard_option}" \
        mode_choice
      case "$mode_choice" in
        1) cluster_mode="autopilot" ;;
        2) cluster_mode="standard" ;;
      esac
    else
      # Zonal location. Autopilot stays on the menu so picking it is still an
      # explicit request that require_creatable_cluster_mode rejects by name,
      # rather than a shape that silently turns into something else.
      prompt_menu "Which shape should the GKE cluster be, if this run creates it?" \
        "${standard_option} (Default)" \
        "${autopilot_option} — not available at a zonal location" \
        mode_choice
      case "$mode_choice" in
        1) cluster_mode="standard" ;;
        2) cluster_mode="autopilot" ;;
      esac
    fi
  fi
  # Nothing asked, nothing passed: installer_common.sh owns the default, and
  # resolve_creatable_cluster_mode applies it. Explaining the demotion is the
  # caller's job so the resolver can echo the mode and nothing else.
  #
  # This matters most on the --gke-cluster-name path, where ask_cluster_shape is
  # false and the check below therefore never runs: a named cluster that does
  # not exist yet would otherwise be written as autopilot at a zone and
  # rejected by the module's precondition at terraform validate, after the
  # whole interview had already been collected.
  local cluster_mode_requested="$cluster_mode"
  cluster_mode="$(resolve_creatable_cluster_mode "$cluster_mode" "$region")"
  # ask_cluster_shape gates the message for the same reason it gates the check
  # below: on both adoption paths no cluster is created by this run, so the
  # advice to "pass --gcp-region with a region" would point at a location the
  # target cluster does not live at. On --gke-cluster-name that is not merely
  # noise — write_tfvars_from_state probes with --location "$REGION", so
  # re-running with the suggested region misses the live cluster, takes the
  # confirmed-NOT_FOUND branch, and creates a second one under -auto-approve.
  if [ "$ask_cluster_shape" = "true" ] && [ -z "$cluster_mode_requested" ] &&
    [ "$cluster_mode" != "$DEFAULT_CLUSTER_MODE" ]; then
    print_info "Location '${region}' is a zone and Autopilot clusters are regional, so a cluster created by this run will be Standard. Pass --gcp-region with a region to get the default Autopilot shape."
  fi

  # Only where a cluster is about to be created. Adopting a discovered cluster
  # replaced $region with that cluster's own location, which may be a zone —
  # and failing an adoption over a location the installer chose itself, for a
  # shape the generator is about to overrule anyway, blames the wrong input.
  # The flag/region pair the caller did supply was already checked above.
  if [ "$ask_cluster_shape" = "true" ]; then
    require_creatable_cluster_mode "$cluster_mode" "$region"
  fi
  print_success "Selected Cluster Name: ${C_BOLD}${cluster_name}${C_RESET}"

  # 6. Chat & Messaging Platform Integration
  print_step "6. Chat & Messaging Integrations Setup"
  # The option the loaded configuration already corresponds to. It is a
  # PRE-SELECTION, not a decision: prompt_menu takes a pre-set choice variable
  # as its default (install.sh:1076), so enter keeps the current integration
  # and any other answer changes it. Every other setting reworked here -- the
  # permission set, gVisor, the Web UI, memory, the model provider -- inherits
  # this way and still asks.
  #
  # SLACK_ENABLED (with SLACK_BOT_TOKEN / SLACK_APP_TOKEN and the other SLACK_*
  # variables) is the non-interactive spelling of the Slack interview, the same
  # variables the Day-2 menu reads. Without it Slack would be reachable only
  # through a controlling tty.
  #
  # Read through is_truthy, not string-compared against the lowercase literal.
  # Every boolean the generator writes goes through hcl_bool -> is_truthy, which
  # accepts True/yes/y/1/on; these two were the only ones that did not, and
  # install.env is a file the documentation now tells operators to hand-write.
  # A string compare against the lowercase literal would read
  # `GOOGLE_CHAT_ENABLED=True` as off, drop chat_choice to 4 and plan the
  # Pub/Sub topic away, while upgrade.sh read the same file as enabled. Every
  # --enable-* toggle is read this way; the ^(true|false)$ validators run in
  # parse_args, on what a caller typed on the command line, so a hand-written
  # spelling in install.env never reaches one.
  local chat_choice=""
  if is_truthy "$PARAM_ENABLE_GOOGLE_CHAT" && is_truthy "${PARAM_ENABLE_SLACK:-$DEFAULT_SLACK_ENABLED}"; then
    chat_choice="3"
  elif is_truthy "$PARAM_ENABLE_GOOGLE_CHAT"; then
    chat_choice="1"
  elif is_truthy "${PARAM_ENABLE_SLACK:-$DEFAULT_SLACK_ENABLED}"; then
    chat_choice="2"
  fi
  # Nothing configured and nobody to ask: "None", as before. Left unset when
  # there IS someone to ask, so prompt_menu falls back to option 1 for a first
  # install exactly as it used to.
  if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
    chat_choice="${chat_choice:-4}"
  fi
  prompt_menu "Select Chat Channel Integration(s):" \
    "Google Chat (Pub/Sub Event Streaming)" \
    "Slack (Socket Mode App)" \
    "Both Google Chat and Slack" \
    "None (CLI & REST API Gateway only)" \
    chat_choice

  local google_chat_enabled="false"
  local slack_enabled="false"
  # Empty by default: the allowlist is opt-in, and an unset list allows all users.
  # PARAM_ALLOWED_USERS carries both --google-chat-allowed-users and the loaded
  # ALLOWED_USERS, so an install that had an allowlist keeps it on a re-run that
  # says nothing.
  local allowed_users="${PARAM_ALLOWED_USERS:-}"
  local allowed_users_hint=""
  if [ -z "$allowed_users" ]; then
    allowed_users_hint="empty list"
  fi
  local chat_project_id="${PARAM_CHAT_PROJECT_ID:-}"
  local chat_summary_project=""
  local chat_summary_project_number=""
  local chat_manage_project="${PARAM_CHAT_MANAGE_PROJECT:-$DEFAULT_CHAT_MANAGE_PROJECT}"
  if ! is_bool_spelling "$chat_manage_project"; then
    print_error "--chat-manage-project must be either true or false."
    exit 1
  fi
  local chat_topic_name="$PARAM_CHAT_TOPIC_NAME"
  local chat_sub_name="${PARAM_CHAT_SUB_NAME:-}"
  local google_chat_mode="$PARAM_GOOGLE_CHAT_MODE"
  if [[ ! "$google_chat_mode" =~ ^(default|debug)$ ]]; then
    print_error "--google-chat-mode must be either 'default' or 'debug'."
    exit 1
  fi
  local google_chat_home_channel="${PARAM_GOOGLE_CHAT_HOME_CHANNEL:-}"
  local google_chat_home_channel_policy="${PARAM_GOOGLE_CHAT_HOME_CHANNEL_POLICY:-}"
  # Seeded from PARAM_SLACK_*, which carry both the --slack-* flags and the
  # loaded SLACK_* keys, so the non-interactive path can carry the Slack
  # settings: prompt_read keeps a non-empty current value there.
  local slack_bot_token="${PARAM_SLACK_BOT_TOKEN:-}"
  local slack_app_token="${PARAM_SLACK_APP_TOKEN:-}"
  local slack_allowed_users="${PARAM_SLACK_ALLOWED_USERS:-}"
  local slack_home_channel="${PARAM_SLACK_HOME_CHANNEL:-}"
  local slack_home_channel_name="${PARAM_SLACK_HOME_CHANNEL_NAME:-}"
  local slack_home_channel_policy="${PARAM_SLACK_HOME_CHANNEL_POLICY:-}"

  # No Slack token check here. The obvious place for one is this step -- Slack
  # is asked for here and the relay cannot open a socket without both tokens --
  # but a refusal here cannot tell "the operator never supplied them" from
  # "write_tfvars_from_state has not run yet". Its Secret-recovery loop
  # (installer_common.sh) reads them off the live Secret whenever kubectl's
  # context is this cluster, which is exactly the fresh-clone adoption case its
  # own comment names as its reason to exist: no install.env, no tokens on the
  # command line, and both sitting in the cluster. require_slack_tokens_after_recovery
  # makes the same check once that loop has had its turn and still before the
  # apply, so nothing is provisioned either way.

  # One definition for both arms that ask it. Arms 2 and 3 ran identical
  # copies, and the copies are what drifted: the "pass the current value, not
  # a bare empty string" fix landed on the GitOps prompts a screen below and
  # not here.
  #
  # Each prompt takes its OWN current value as the default. A bare "" only
  # looks harmless -- prompt_read keeps a non-empty current value on the
  # non-interactive path (install.sh:998), but the interactive branch applies
  # the default argument, and `[ -z "$input_val" ] && [ -n "$default_val" ]`
  # is false when that default is empty, so it falls through and assigns the
  # empty string, so a bare "" default clears the tokens, the home channel and
  # the Slack allowlist. The tokens are usually
  # rescued by the Secret-recovery loop in installer_common.sh; the allowlist
  # is not, and an empty slack_allowed_users means every workspace member may
  # talk to the agent.
  #
  # The allowlist also took $allowed_users -- the GOOGLE CHAT list -- which on
  # arm 3 replaced the Slack allowlist with the Chat one.
  _prompt_slack_settings() {
    # A secret must not be echoed back as a visible "[default: xoxb-…]", so the
    # tokens pass a label instead of letting prompt_read print the value.
    local bot_hint="" app_hint="" slack_allowed_hint=""
    [ -n "$slack_bot_token" ] && bot_hint="keep existing"
    [ -n "$slack_app_token" ] && app_hint="keep existing"
    # Same shape as allowed_users_hint above: an empty list has to read as a
    # deliberate choice rather than as a missing default.
    [ -z "$slack_allowed_users" ] && slack_allowed_hint="empty list"
    # The A2A gateway takes Slack, with Google Chat on or off, and it takes
    # one bot token, member IDs and
    # a channel id. Those prompts say so and ask again on an answer the
    # gateway cannot use, rather than let the refusal after this step throw
    # the interview away. A run with nobody
    # to ask keeps its values, and that refusal is its check.
    if slack_moves_to_a2a_gateway true; then
      _prompt_slack_settings_for_gateway
      return 0
    fi
    prompt_read "Slack Bot Tokens (xoxb-..., comma-separated for several workspaces)" \
      slack_bot_token "$slack_bot_token" true "$bot_hint"
    prompt_read "Slack App Token (xapp-...)" slack_app_token "$slack_app_token" true "$app_hint"
    prompt_read "Allowed Slack member IDs (comma-separated, e.g. U0123ABCD; not emails)" \
      slack_allowed_users "$slack_allowed_users" false "$slack_allowed_hint"
    prompt_read "Slack Home Channel ID (optional, e.g. C0123456789)" \
      slack_home_channel "$slack_home_channel"
    prompt_read "Slack Home Channel Name (optional, e.g. #gke-alerts)" \
      slack_home_channel_name "$slack_home_channel_name"
  }

  # _prompt_slack_settings when the A2A gateway takes Slack. Reads the hints
  # _prompt_slack_settings set (bash scopes them dynamically).
  _prompt_slack_settings_for_gateway() {
    local can_ask=true bad=""
    if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
      can_ask=false
    fi
    while :; do
      prompt_read "Slack Bot Token (xoxb-..., one workspace: the A2A gateway takes a single token)" \
        slack_bot_token "$slack_bot_token" true "$bot_hint"
      bad="$(slack_bot_token_list_count "$slack_bot_token")"
      if [ -z "$bad" ] && slack_bot_token_has_separator "$slack_bot_token"; then bad=stray; fi
      { [ -n "$bad" ] && $can_ask; } || break
      if [ "$bad" = stray ]; then
        print_error "SLACK_BOT_TOKEN holds a comma or space. The A2A gateway takes one bot token as it is; enter it without one."
      else
        print_error "SLACK_BOT_TOKEN holds ${bad} tokens. The A2A gateway takes one workspace's bot token; enter one."
      fi
      # Not the re-ask's default: prompt_read prints a default it has no
      # label for, and this one is the list just typed under read -s.
      slack_bot_token="" bot_hint=""
    done
    prompt_read "Slack App Token (xapp-...)" slack_app_token "$slack_app_token" true "$app_hint"
    while :; do
      prompt_read "Allowed Slack member IDs (comma-separated, such as U0123ABCD; not emails)" \
        slack_allowed_users "$slack_allowed_users" false "$slack_allowed_hint"
      bad="$(slack_allowlist_emails "$slack_allowed_users")"
      { [ -n "$bad" ] && $can_ask; } || break
      print_error "These look like emails: ${bad}. The A2A gateway matches the allowlist against Slack member IDs exactly. Find one in Slack: open the person's profile, choose ⋮ (More), then Copy member ID."
      # The refused list stays the default (an empty one would admit
      # everyone), so the hint shows it rather than a label for another.
      slack_allowed_hint=""
    done
    while :; do
      prompt_read "Slack Home Channel ID (a channel ID such as C0123456789; alerts and reports post there)" \
        slack_home_channel "$slack_home_channel"
      bad="$(slack_home_channel_not_an_id "$slack_home_channel")"
      if [ -n "$bad" ] && $can_ask; then
        print_error "'${bad}' is not a Slack channel id (C... or G...). The id is at the bottom of the channel details' About tab."
        # Not the re-ask's default: prompt_read turns an empty answer into
        # the default, so a bad one could never be cleared.
        slack_home_channel=""
        continue
      fi
      _confirm_no_home_channel SLACK_HOME_CHANNEL "$slack_home_channel" "$can_ask" && break
    done
    prompt_read "Slack Home Channel Name (optional, e.g. #gke-alerts)" \
      slack_home_channel_name "$slack_home_channel_name"
  }

  _prompt_google_chat_settings() {
    prompt_read "Allowed User Email(s) for Google Chat (comma-separated, empty allows all users)" \
      allowed_users "$allowed_users" false "$allowed_users_hint"
    chat_project_id="${chat_project_id:-}"
    prompt_read "Google Chat GCP Project ID (optional, empty uses ${project_id:-the install project})" \
      chat_project_id "$chat_project_id"
    prompt_read "Pub/Sub Topic Name for Google Chat" chat_topic_name "$chat_topic_name"

    local state_sub="" state_rc=0
    state_sub="$(tf_state_chat_subscription_name "$project_id" "$cluster_name")" || state_rc=$?
    if [ "$state_rc" -eq "$TF_STATE_RC_UNREADABLE" ]; then
      print_warning "Could not determine if Google Chat Pub/Sub subscription is in Terraform state (see above); proceeding with configuration." >&2
    fi

    local default_sub
    if [ -n "$state_sub" ]; then
      default_sub="$state_sub"
    elif [ -n "${CLI_CHAT_SUB_NAME:-}" ]; then
      default_sub="$CLI_CHAT_SUB_NAME"
    elif [ -n "${PARAM_CHAT_SUB_NAME:-}" ] && [ "$PARAM_CHAT_SUB_NAME" != "$DEFAULT_CHAT_SUB_NAME" ]; then
      default_sub="$PARAM_CHAT_SUB_NAME"
    else
      default_sub="$(derive_chat_sub_name "$chat_topic_name")"
    fi
    chat_sub_name="$default_sub"
    prompt_read "Pub/Sub Subscription Name for Google Chat" chat_sub_name "$chat_sub_name"
    local can_ask=true
    if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
      can_ask=false
    fi
    while :; do
      prompt_read "Google Chat Home Channel / Space ID (e.g. spaces/AAAA...; alerts and reports post there)" \
        google_chat_home_channel "$google_chat_home_channel"
      _confirm_no_home_channel GOOGLE_CHAT_HOME_CHANNEL "$google_chat_home_channel" "$can_ask" && break
    done
  }

  # The A2A gateway posts alerts and reports only to a home channel (#3320).
  # An empty answer is allowed, after a warning and a yes:
  # true to keep the answer, false to ask again. $1 the key, $2 the answer,
  # $3 whether anyone can be asked. With nobody to ask it keeps the answer;
  # the warning before the apply and the closing summary say it then. The
  # warning names the other platform's home channel when it holds a value
  # already: an answer (Google Chat is asked first), a flag or install.env.
  _confirm_no_home_channel() {
    local home keep="" set_platform
    home="$(trim_go_space "${2:-}")"
    [ -z "$home" ] && [ "${3:-}" = "true" ] || return 0
    set_platform="$(gateway_home_channel_set_platform \
      "$slack_enabled" "$google_chat_enabled" "$slack_home_channel" "$google_chat_home_channel")"
    print_warning "$(gateway_home_channel_unset_message "$1" "$set_platform")"
    prompt_read "Continue without a home channel for now? (y/N)" keep "n"
    case "$keep" in [yY] | [yY][eE][sS]) return 0 ;; esac
    return 1
  }

  # Both chat platforms are opt-in and default off, so this is the common
  # install, and the terminal is the only way to reach the agent. Printed again
  # at the end of main(), beside the Google Chat and Slack instructions.
  #
  # project_id, region and cluster_name are all set by earlier steps, and
  # NAMESPACE is exported before the menu runs.
  _prompt_no_chat_enabled() {
    # after_summary is true for the repeat at the end of main(), where the
    # component summary has already printed the web console command.
    local after_summary="${1:-false}"
    print_info "Chat integrations disabled. Agent will operate via CLI / REST API Gateway."
    # The CR carries the NoChatPlatform condition, which says where the
    # agent's findings go.
    print_info "The PlatformAgent carries the NoChatPlatform condition, which says where the agent's findings go instead of chat."

    # gcloud rejects --dns-endpoint on clusters without an external DNS
    # endpoint, so print the resolved flag rather than a literal one. Resolved
    # up here because it can warn on stderr, which would otherwise split the
    # block below.
    #
    # This is step 6 of the interview and the apply that creates the cluster is
    # step 12, so on a fresh install -- and on every --dry-run and
    # --generate-only run -- there is nothing to describe yet. That is not a
    # failure: the helper leaves GKE_DNS_ENDPOINT_FLAG empty and the command
    # below prints without --dns-endpoint, which is the only command there is
    # anything to print before the cluster exists. The copy in the completion
    # banner runs after the apply and resolves the real flag.
    #
    # What keeps that miss silent is `trap - ERR` inside the helper's own
    # describe, not the guard here: bash 3.2 runs the inherited ERR trap in the
    # substitution's subshell, which nothing on this line can reach. The guard
    # covers the other half -- a non-zero return from the helper -- and matches
    # the two get-credentials sites further down. The reset keeps the variable
    # defined whatever the helper does.
    GKE_DNS_ENDPOINT_FLAG=""
    gke_dns_endpoint_flag "$cluster_name" "$region" "$project_id" || true

    echo ""
    echo -e "${C_CYAN}${C_BOLD}--- [Talking to the Agent from a Terminal] ---${C_RESET}"
    echo -e "With no chat platform, the terminal is the way in. Point kubectl at the cluster,"
    echo -e "then open a Hermes session in the agent container:"
    echo ""
    # The `:+` keeps the empty flag from leaving a trailing space.
    echo -e "  ${C_BOLD}gcloud container clusters get-credentials ${cluster_name} --location ${region} --project ${project_id}${GKE_DNS_ENDPOINT_FLAG:+ ${GKE_DNS_ENDPOINT_FLAG}}${C_RESET}"
    echo -e "  ${C_BOLD}kubectl exec -it deploy/${PLATFORM_AGENT_DEPLOYMENT} -n ${NAMESPACE:-$DEFAULT_NAMESPACE} -c ${PLATFORM_AGENT_CONTAINER} -- hermes -p ${PLATFORM_AGENT_HERMES_PROFILE}${C_RESET}"
    echo ""
    # The pod runs three containers and hosts more than one Hermes profile, so
    # a command missing -c or -p lands somewhere by accident.
    echo -e "  ${C_CYAN}-p ${PLATFORM_AGENT_HERMES_PROFILE} reaches the Platform Agent directly, bypassing the Planning${C_RESET}"
    echo -e "  ${C_CYAN}Agent front door where a chat message would have landed.${C_RESET}"
    echo ""
    # The file this install writes records both toggles as false, and a
    # --enable-google-chat or --enable-slack that disagrees with it is refused
    # (check_flag_against_install_env), so the key is the way to turn one on.
    # It records both allowlists empty too, and install.sh does not change a
    # key the file assigns, so the allowlist is set in the file beside the
    # toggle.
    echo -e "  To add a chat platform later, edit install.env and re-run ${C_BOLD}./install.sh${C_RESET}:"
    echo -e "    Google Chat: ${C_BOLD}GOOGLE_CHAT_ENABLED=true${C_RESET} and ${C_BOLD}ALLOWED_USERS=${C_RESET}<emails> (or use ${C_BOLD}./install.sh --menu${C_RESET})"
    echo -e "    Slack: ${C_BOLD}SLACK_ENABLED=true${C_RESET} and ${C_BOLD}SLACK_ALLOWED_USERS=${C_RESET}<member IDs, e.g. U0123ABCD>, re-run with --slack-bot-token and --slack-app-token"
    echo -e "  An allowlist left empty admits every user. --enable-google-chat and --enable-slack are refused over a file that records the key the other way."
    if is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-$DEFAULT_ENABLE_WEB_CONSOLE}}"; then
      if [ "$after_summary" = "true" ]; then
        # The component summary just above already printed the command.
        echo -e "  For a browser chat page instead of a terminal, use the Web Console command in the summary above."
      else
        echo ""
        print_web_console_access "${NAMESPACE:-$DEFAULT_NAMESPACE}"
      fi
    else
      echo -e "  For a browser chat page instead of a terminal, re-run with ${C_BOLD}--enable-web-console${C_RESET}."
    fi
  }

  case "$chat_choice" in
    1)
      google_chat_enabled="true"
      _prompt_google_chat_settings
      ;;
    2)
      slack_enabled="true"
      _prompt_slack_settings
      ;;
    3)
      google_chat_enabled="true"
      slack_enabled="true"
      _prompt_google_chat_settings
      _prompt_slack_settings
      ;;
    4)
      _prompt_no_chat_enabled
      ;;
  esac
  # The Slack settings are settled here, whether from a flag, install.env or
  # an answer. If Slack moves to the A2A gateway, the settings it
  # cannot use (an email in the allowlist, a home channel that is not a
  # channel id, a list of bot tokens) are refused now, before the generator,
  # install.env or any apply. A token the generator recovers from the live
  # Secret is checked after it. A --dry-run applies nothing, so it is warned
  # there instead, once, with the recovered token included.
  if [ "$PARAM_DRY_RUN" != "true" ]; then
    refuse_slack_gateway_settings "$slack_enabled" "$google_chat_enabled" "$slack_allowed_users" "$slack_home_channel" "$slack_bot_token" flags || exit 1
  fi

  # 7. LLM Model Provider Selection & API Key Auto-Discovery
  print_step "7. AI Model Provider Credentials"
  local model_provider="$PARAM_MODEL_PROVIDER"
  if ! is_valid_model_provider "$model_provider"; then
    if [ "$model_provider" = "chatgpt" ]; then
      print_error "Model provider 'chatgpt' is not supported: a ChatGPT subscription needs an OAuth token store the chart does not ship. Use openai with an API key."
    else
      print_error "Unsupported model provider '$model_provider'. Use gemini, vertex_ai, anthropic, openai, openai_compatible, sap, or a LiteLLM provider slug (lowercase letters, digits and underscores) with --model-default-name."
    fi
    exit 1
  fi
  local model_default_name="${PARAM_MODEL_DEFAULT_NAME:-${MODEL_DEFAULT_NAME:-}}"
  if [ -z "$model_default_name" ]; then
    model_default_name="$(default_model_for_provider "$model_provider")"
  fi
  model_default_name="$(openai_compatible_model_for_run "$model_provider" "$model_default_name" "$PARAM_MODEL_DEFAULT_NAME_PASSED" "${MODEL_PROVIDER:-}")"
  local model_max_tokens="${PARAM_MODEL_MAX_TOKENS:-${MODEL_MAX_TOKENS:-}}"
  validate_model_max_tokens || exit 1
  local redaction_ip_action="${PARAM_LITELLM_REDACTION_IP_ACTION:-$DEFAULT_LITELLM_REDACTION_IP_ACTION}"
  # Checked here as well as in the generator, so a bad value stops the run
  # before the rest of the interview rather than after it. A misspelt toggle is
  # refused rather than read as off. While redaction is off the recorded IP
  # action and rules are inert, as in the generator; an IP action typed on this
  # run is checked either way. Empty is unset, the chart's default (on), and
  # stays empty: the chart reads an explicit true as an opt-in that keeps IP
  # pseudonymisation when no IP action is set, so the default must not be
  # recorded or passed as true (#8467).
  local redaction_enabled="${PARAM_LITELLM_REDACTION_ENABLED:-$DEFAULT_LITELLM_REDACTION_ENABLED}"
  if [ -n "$redaction_enabled" ] && ! is_bool_spelling "$redaction_enabled"; then
    print_error "LITELLM_REDACTION_ENABLED='${redaction_enabled}' is neither true nor false. Fix it in install.env."
    exit 1
  fi
  local redaction_on="false"
  if [ -z "$redaction_enabled" ] || is_truthy "$redaction_enabled"; then
    redaction_on="true"
  fi
  if [ "$redaction_on" = "true" ] || [ "${PARAM_LITELLM_REDACTION_IP_ACTION_PASSED:-false}" = "true" ]; then
    validate_litellm_redaction_ip_action || exit 1
  fi
  if [ "$redaction_on" = "true" ] && [ -n "${LITELLM_REDACTION_RULES:-}" ]; then
    hcl_redaction_rules "$LITELLM_REDACTION_RULES" >/dev/null || exit 1
  fi
  # The scoped service account pool, checked here for the same reason as the
  # toggle above: a misspelt switch is refused rather than read as off, and a
  # cap the module would refuse is named with its key before the interview.
  local scoped_sa_pool_enabled="${PARAM_SCOPED_SA_POOL_ENABLED:-$SCOPED_SA_POOL_ENABLED_DEFAULT}"
  if ! is_bool_spelling "$scoped_sa_pool_enabled"; then
    print_error "SCOPED_SA_POOL_ENABLED='${scoped_sa_pool_enabled}' is neither true nor false. Fix it in install.env."
    exit 1
  fi
  local scoped_sa_pool_max_accounts="${PARAM_SCOPED_SA_POOL_MAX_ACCOUNTS:-}"
  require_scoped_sa_pool_max_accounts "$scoped_sa_pool_max_accounts" || exit 1

  # Vertex authenticates with Workload Identity rather than an API key, so these
  # two are the only credentials it needs. The project defaults to the install
  # target; the location does not, because a model is only callable from a
  # location that serves it and the cluster's region often is not one — see
  # DEFAULT_VERTEX_LOCATION in scripts/installer/installer_common.sh.
  local vertex_project_id="${PARAM_VERTEX_PROJECT_ID:-$project_id}"
  local vertex_location="${PARAM_VERTEX_LOCATION:-$DEFAULT_VERTEX_LOCATION}"
  # Loud like --enable-gvisor and --enable-hermes-dashboard, not lenient like the chat booleans:
  # a typo read as false would silently skip the two serving-project resources,
  # and the first sign would be the gateway's 403 on its first model call.
  local vertex_manage_serving_project="${PARAM_VERTEX_MANAGE_SERVING_PROJECT:-$DEFAULT_VERTEX_MANAGE_SERVING_PROJECT}"
  if [[ ! "$vertex_manage_serving_project" =~ ^(true|false)$ ]]; then
    print_error "--vertex-manage-serving-project must be either true or false."
    exit 1
  fi

  local detected_gemini_key="${PARAM_GEMINI_API_KEY:-${GEMINI_API_KEY:-}}"
  if [ -z "$detected_gemini_key" ]; then
    detected_gemini_key=$(gcloud secrets versions access latest --secret="${GEMINI_API_KEY_SECRET_NAME:-$DEFAULT_GEMINI_API_KEY_SECRET_NAME}" --project="$project_id" --quiet 2>/dev/null || echo "")
  fi
  local gemini_api_key="${detected_gemini_key:-}"
  local openai_api_key="${PARAM_OPENAI_API_KEY:-}"
  local anthropic_api_key="${PARAM_ANTHROPIC_API_KEY:-}"
  local openai_compatible_api_base="${PARAM_OPENAI_COMPATIBLE_API_BASE:-}"
  local openai_compatible_target_port="${PARAM_OPENAI_COMPATIBLE_TARGET_PORT:-}"
  local openai_compatible_egress_cidrs="${PARAM_OPENAI_COMPATIBLE_EGRESS_CIDRS:-}"
  local openai_compatible_ca_secret_name="${PARAM_OPENAI_COMPATIBLE_CA_SECRET_NAME:-}"
  local openai_compatible_api_key="${PARAM_OPENAI_COMPATIBLE_API_KEY:-}"
  local litellm_env_secret_name="${PARAM_LITELLM_ENV_SECRET_NAME:-}"

  if [ "$PARAM_NON_INTERACTIVE" != "true" ]; then
    # Pre-set to the provider already configured, so pressing enter keeps it.
    # Every arm below assigns unconditionally, so an unseeded menu would reset
    # the configured provider.
    local model_choice=""
    case "$model_provider" in
      gemini) model_choice="1" ;;
      vertex_ai) model_choice="2" ;;
      openai) model_choice="3" ;;
      anthropic) model_choice="4" ;;
      openai_compatible) model_choice="5" ;;
      # sap, and any other LiteLLM provider slug.
      *) model_choice="6" ;;
    esac
    prompt_menu "Select Model Provider for the Platform Agent:" \
      "Google Gemini (Recommended: $(default_model_for_provider gemini) / Gemini API)" \
      "Google Vertex AI / Model Garden (no API key — Workload Identity)" \
      "OpenAI ($(default_model_for_provider openai) / OpenAI API)" \
      "Anthropic ($(default_model_for_provider anthropic) / Anthropic API)" \
      "OpenAI-compatible server (vLLM, TGI, an internal gateway; you name the model)" \
      "SAP AI Core, or another LiteLLM provider (sap, azure, bedrock, ...; credentials in a Secret you create)" \
      model_choice

    # A model the install already pins survives a re-run that leaves the
    # provider alone; changing provider has to take the new provider's default,
    # because the old model name is not valid for it. An arm that assigned
    # unconditionally would downgrade a pinned MODEL_DEFAULT_NAME to the
    # provider default on a re-run that changed nothing.
    local model_provider_was="$model_provider"
    local model_name_was="$model_default_name"
    case "$model_choice" in
      1)
        model_provider="gemini"
        if [ "$model_provider_was" != "gemini" ] || [ -z "$model_name_was" ]; then
          model_default_name="$(default_model_for_provider gemini)"
        fi
        local detected_key="${GEMINI_API_KEY:-}"
        if [ -z "$detected_key" ]; then
          detected_key=$(gcloud secrets versions access latest --secret="${GEMINI_API_KEY_SECRET_NAME:-$DEFAULT_GEMINI_API_KEY_SECRET_NAME}" --project="$project_id" --quiet 2>/dev/null || echo "")
        fi
        prompt_read "Gemini API Key" gemini_api_key "$detected_key" true
        ;;
      2)
        model_provider="vertex_ai"
        prompt_read "Vertex AI Project ID" vertex_project_id "$vertex_project_id"
        prompt_read "Vertex AI Location" vertex_location "$vertex_location"
        local vertex_model_default
        vertex_model_default="$(default_model_for_provider vertex_ai)"
        if [ "$model_provider_was" = "vertex_ai" ] && [ -n "$model_name_was" ]; then
          vertex_model_default="$model_name_was"
        fi
        prompt_read "Vertex Model ID (publisher model, e.g. $(default_model_for_provider vertex_ai))" model_default_name "$vertex_model_default"
        ;;
      3)
        model_provider="openai"
        if [ "$model_provider_was" != "openai" ] || [ -z "$model_name_was" ]; then
          model_default_name="$(default_model_for_provider openai)"
        fi
        prompt_read "OpenAI API Key" openai_api_key "${OPENAI_API_KEY:-}" true
        ;;
      4)
        model_provider="anthropic"
        if [ "$model_provider_was" != "anthropic" ] || [ -z "$model_name_was" ]; then
          model_default_name="$(default_model_for_provider anthropic)"
        fi
        prompt_read "Anthropic API Key" anthropic_api_key "${ANTHROPIC_API_KEY:-}" true
        ;;
      5)
        model_provider="openai_compatible"
        [ "$model_provider_was" = "openai_compatible" ] || model_default_name=""
        prompt_openai_compatible_settings model_default_name openai_compatible_api_base \
          openai_compatible_target_port openai_compatible_egress_cidrs \
          openai_compatible_api_key openai_compatible_ca_secret_name
        ;;
      6)
        prompt_litellm_env_secret_provider model_provider model_default_name litellm_env_secret_name || exit 1
        ;;
    esac
  fi

  # The chart refuses the render without these, so the run stops here, before
  # anything is built, whatever the provider.
  validate_model_provider_inputs "$model_provider" "$model_default_name" || exit 1
  validate_litellm_env_secret_name "$litellm_env_secret_name" || exit 1
  case "$model_provider" in
    gemini)
      [ -n "$gemini_api_key" ] || print_warning "No Gemini API key was provided; the agent will require a credential update before model calls can succeed."
      ;;
    vertex_ai)
      print_info "Vertex AI needs no API key: LiteLLM authenticates as ${LITELLM_GSA_NAME:-$DEFAULT_LITELLM_GSA_NAME}@${project_id}.iam.gserviceaccount.com via Workload Identity."
      print_info "Serving ${model_default_name} from projects/${vertex_project_id}/locations/${vertex_location}."
      if [ "$vertex_manage_serving_project" != "true" ]; then
        print_info "The install will not touch project ${vertex_project_id}. Enable aiplatform.googleapis.com there and grant roles/aiplatform.user to ${LITELLM_GSA_NAME:-$DEFAULT_LITELLM_GSA_NAME}@${project_id}.iam.gserviceaccount.com yourself; model calls fail until you do."
        print_info "If an earlier apply of this install created that grant, remove both serving-project resources from Terraform state before continuing, or this apply revokes it — terraform/examples/full-install/README.md names the two addresses."
      fi
      # The literal, not $DEFAULT_VERTEX_LOCATION: this warns about a property
      # of the global endpoint, not about the default being in effect. Tying it
      # to the constant would fire with false text if the default ever moved to
      # a region, and stay silent for an explicit --vertex-location=global.
      #
      # An `if` rather than `[ ... ] && ...`: the AND-list form returns non-zero
      # whenever the test fails, which is a live hazard under this file's
      # `set -Eeuo pipefail` the moment it becomes the last statement in a
      # function. The `||` idiom used elsewhere in this case block always
      # returns 0; the `&&` form does not.
      if [ "$vertex_location" = "global" ]; then
        print_warning "The global endpoint gives no in-region ML processing guarantee. Pass --vertex-location=<region> if you have a data-residency requirement."
      fi
      ;;
    openai)
      [ -n "$openai_api_key" ] || print_warning "No OpenAI API key was provided; the agent will require a credential update before model calls can succeed."
      ;;
    anthropic)
      [ -n "$anthropic_api_key" ] || print_warning "No Anthropic API key was provided; the agent will require a credential update before model calls can succeed."
      ;;
    openai_compatible)
      # Loud, unlike the missing keys above: a keyless install still deploys,
      # and this one cannot render.
      validate_openai_compatible_inputs "$model_provider" "$model_default_name" "$openai_compatible_api_base" \
        "$openai_compatible_target_port" "$openai_compatible_egress_cidrs" "$openai_compatible_ca_secret_name" || exit 1
      print_info "Serving ${model_default_name} from ${openai_compatible_api_base} through the gateway."
      if [ -n "$litellm_env_secret_name" ]; then
        print_info "With OPENAI_COMPATIBLE_OAUTH_TOKEN_URL, _CLIENT_ID and _CLIENT_SECRET in the Secret ${litellm_env_secret_name}, the gateway exchanges them for the server's bearer token."
      fi
      ;;
    *)
      # sap, and any other LiteLLM provider slug: the credentials live in the
      # Secret, which the install names and never creates.
      if [ -z "$litellm_env_secret_name" ]; then
        print_warning "No credentials Secret was named (--litellm-env-secret); the gateway cannot authenticate to ${model_provider} until one exists and a re-run names it."
      else
        print_info "Serving ${model_default_name} through ${model_provider}; the gateway reads its credentials from the Secret ${litellm_env_secret_name} in ${NAMESPACE:-$DEFAULT_NAMESPACE}, which must exist before the first model call."
      fi
      ;;
  esac

  # 8. GitOps Infrastructure Repository Connection
  print_step "8. GitOps Infrastructure Repository Setup"

  # A leading ~ survived the early preflight untouched, because the function
  # that resolves it lives in installer_common.sh and that file was not sourced
  # yet. Resolved here, ahead of every test and every copy below, so the whole
  # step judges one real path.
  if [ -n "$PARAM_GITHUB_PEM_PATH" ]; then
    PARAM_GITHUB_PEM_PATH="$(expand_tilde_path "$PARAM_GITHUB_PEM_PATH")"
  fi

  # The half of the PEM decision the early preflight could not make. Called
  # here because by this point installer_common.sh is sourced,
  # resolve_shared_defaults has filled the keyring and key, gcloud is
  # authenticated, and project and region are settled -- step 5 can still
  # change the region, and it has run. Called before the locals below copy
  # PARAM_GITHUB_PEM_PATH, so every consumer in this step sees one answer.
  apply_minter_name_defaults "$project_id" "$cluster_name"
  resolve_missing_pem_against_kms "$region" "$project_id" || exit 1

  local github_org="$PARAM_GITOPS_ORG"
  local github_repo="$PARAM_GITOPS_REPO"
  local github_app_id="$PARAM_GITHUB_APP_ID"
  local kms_keyring="$PARAM_KMS_KEYRING"
  local kms_key="$PARAM_KMS_KEY"
  local github_pem_path="$PARAM_GITHUB_PEM_PATH"

  # The forge comes first: a GitLab repository has no GitHub organization, App
  # or token minter, so the GitHub interview below does not apply to it.
  ask_gitops_forge
  if [ "$PARAM_GITOPS_FORGE" = "gitlab" ]; then
    # No GitHub org and no minter: write_tfvars_from_state renders neither for
    # GitLab, and the CR names the forge and its token Secret instead.
    github_org=""
    github_app_id=""
    github_pem_path=""
    PARAM_GITHUB_APP_ID=""
    PARAM_GITHUB_PEM_PATH=""
    if [ "$PARAM_NON_INTERACTIVE" != "true" ]; then
      # A single name is the GitHub default (or a GitHub repository) the
      # forge question was asked over; a GitLab project has no default path.
      interview_gitlab_forge
    else
      validate_gitops_forge_flags || exit 1
      github_repo="$PARAM_GITOPS_REPO"
    fi
  elif [ "$PARAM_GITOPS_FORGE" = "bitbucket" ] || [ "$PARAM_GITOPS_FORGE" = "bitbucket-datacenter" ]; then
    # As GitLab: no GitHub org and no minter. The forge itself comes from
    # --gitops-forge or install.env; the interview's forge menu does not offer
    # it, so this block asks only for what the flags left out.
    github_org=""
    github_app_id=""
    github_pem_path=""
    PARAM_GITHUB_APP_ID=""
    PARAM_GITHUB_PEM_PATH=""
    if [ "$PARAM_NON_INTERACTIVE" != "true" ]; then
      interview_bitbucket_forge
    else
      validate_gitops_forge_flags || exit 1
      github_repo="$PARAM_GITOPS_REPO"
    fi
  elif [ "$PARAM_NON_INTERACTIVE" != "true" ]; then
    # An install that already names an org has a repository to connect, so
    # option 2 is what pressing enter should mean. Options 1 and 2 run the same
    # block, so this only makes the offered wording match the install — what
    # actually keeps GITOPS_ORG and the minter credentials across a re-run is
    # that each prompt below defaults to the loaded value.
    local gitops_choice=""
    if [ -n "$github_org" ]; then
      gitops_choice="2"
    fi
    if [ "$GITOPS_INTERVIEW_DECLINED" = "true" ]; then
      # The forge menu already took the answer: no second menu to decline.
      gitops_choice="3"
    else
      prompt_menu "Would you like to connect or create a GitOps repo for automated PRs?" \
        "Create a NEW GitHub Repository automatically (Recommended)" \
        "Connect an EXISTING GitHub Repository" \
        "Skip for now (Can be enabled later)" \
        gitops_choice
    fi

    if [ "$gitops_choice" = "1" ] || [ "$gitops_choice" = "2" ]; then
      # The repo must be organization-owned: the token minter resolves App
      # installations at /orgs/{org}/installation, which does not exist for
      # personal accounts. So the default offered here is the operator's first
      # organization, never their login — suggesting a username would guarantee
      # the failure below.
      local detected_gh_org=""
      if [ -n "${PARAM_GITOPS_HOST:-}" ]; then
        detected_gh_org=$(gh api --hostname "$PARAM_GITOPS_HOST" user/orgs -q '.[0].login' 2>/dev/null || echo "")
      else
        detected_gh_org=$(gh api user/orgs -q '.[0].login' 2>/dev/null || echo "")
      fi
      print_info "The GitOps repo must belong to a GitHub organization; a personal account cannot"
      print_info "mint tokens. A free organization is enough."
      # Every default below is the loaded value first, the project default or
      # the probe second. prompt_read assigns the empty input when its default
      # is empty, so passing a bare "" here meant pressing enter through the
      # interview cleared GITHUB_APP_ID and the PEM path on an install that had
      # them — write_tfvars_from_state's three-way guard then set
      # enable_github_minter = false and the apply removed the minter.
      while true; do
        prompt_read "GitHub Organization" github_org "${github_org:-$detected_gh_org}"

        local org_problem=""
        if [ -z "$github_org" ]; then
          org_problem="A GitHub organization is required to connect a GitOps repo."
        elif ! is_truthy "${SKIP_GITHUB_ORG_CHECK:-false}"; then
          case "$(github_account_type "$github_org" "${PARAM_GITOPS_HOST:-}" "$(gitops_ca_file_for_check)")" in
            organization) ;;
            user) org_problem="'${github_org}' is a personal GitHub account, not an organization. The token minter cannot mint tokens for it." ;;
            missing) org_problem="'${github_org}' does not exist on ${PARAM_GITOPS_HOST:-GitHub}. Check the spelling." ;;
            *) print_warning "Could not reach ${PARAM_GITOPS_HOST:-GitHub} to verify '${github_org}'; continuing." ;;
          esac
        fi
        [ -z "$org_problem" ] && break

        print_error "$org_problem"
        # The minter cannot mint tokens for a personal account, and a
        # non-organization owner would only surface as a failure after the
        # cluster, node pools and operator are already built. Settle it
        # here, while nothing has been created yet.
        if [ "$PARAM_NON_INTERACTIVE" = "true" ] || ! has_controlling_tty; then
          print_error "Set GITOPS_ORG to an organization and re-run, or export SKIP_GITHUB_ORG_CHECK=true to bypass this check."
          exit 1
        fi
      done
      prompt_read "GitOps Repository Name" github_repo "${github_repo}"

      print_info "GitHub access uses the short-lived GitHub App token minter."
      prompt_read "GitHub App ID (optional, press Enter to skip token minter)" github_app_id "${github_app_id}"
      # Asked again here, rather than refused after the KMS questions: the App's
      # name in place of its number is the usual slip (#3076).
      while [ -n "$github_app_id" ] && ! validate_github_app_id "$github_app_id" "GitHub App ID"; do
        has_controlling_tty && [ "$PARAM_NON_INTERACTIVE" != "true" ] || exit 1
        prompt_read "GitHub App ID (its number; press Enter to skip token minter)" github_app_id ""
      done
      if [ -n "$github_app_id" ]; then
        prompt_read "Cloud KMS Keyring Name" kms_keyring "${kms_keyring}"
        prompt_read "Cloud KMS Key Name" kms_key "${kms_key}"

        local kms_loc existing_kms_ver=""
        kms_loc="$(derive_kms_location "$region")"
        confirm_minter_key_owner "$kms_keyring" "$kms_key" "$kms_loc" "$project_id" "$cluster_name" || exit 1
        existing_kms_ver="$(kms_key_enabled_version "$kms_key" "$kms_keyring" "$kms_loc" "$project_id" 2>/dev/null || echo "")"
        if [ -n "$existing_kms_ver" ]; then
          print_success "Cloud KMS key ${kms_keyring}/${kms_key} already has an ENABLED version (${existing_kms_ver}); skipping PEM prompt."
        else
          while true; do
            prompt_read "Path to downloaded GitHub App Private Key (.pem)" github_pem_path "${github_pem_path}"
            if [ -z "$github_pem_path" ]; then
              print_warning "No PEM path entered. The token minter will be deferred unless key version 1 is imported into KMS."
              break
            fi
            github_pem_path="$(expand_tilde_path "$github_pem_path")"
            if [ -f "$github_pem_path" ]; then
              break
            fi
            print_error "File not found: '${github_pem_path}'. Please enter a valid path to your .pem file, or leave blank to defer."
          done
          if [ -n "$github_pem_path" ] && [ -f "$github_pem_path" ]; then
            if ! command -v go >/dev/null 2>&1; then
              # Say it now, install it later. This runs inside step 8, which
              # --dry-run and --generate-only both cross before they exit, and
              # auto_install_tool exits 1 in the first and `sudo apt-get
              # install`s in the second. Neither mode imports anything, so
              # neither has any business refusing over Go or putting a package
              # on the operator's machine. import_github_pem makes the same
              # check where the toolchain is actually about to be used.
              print_warning "Go toolchain ('go') is required to import the GitHub App private key into Cloud KMS via the Minty CLI; the installer will offer to install it when the import runs."
            fi
          fi
        fi
      else
        print_info "No GitHub App ID entered; skipping token minter setup."
        github_pem_path=""
      fi
    else
      # Deliberately not clearing github_org / github_repo / github_app_id /
      # github_pem_path here. "Skip for now" is the operator declining the
      # interview, not asking for a teardown, and the four names are exactly
      # the ones write_tfvars_from_state's three-way guard reads
      # (scripts/installer/installer_common.sh): emptying them renders
      # enable_github_minter = false, and the apply then removes a deployed
      # minter's GSA, its Workload Identity binding, and the chart's
      # Deployment, Service, NetworkPolicy and KSA — while install.env, which
      # this run does not rewrite, goes on recording a minter that is gone.
      #
      # On a fresh install they are already empty, so the minter is skipped
      # either way and this arm changes nothing. On a re-run the loaded values
      # are the whole reason the minter survives. The comment above the
      # interview prompts makes the same point about empty defaults.
      if [ -n "$github_org" ] || [ -n "$github_app_id" ]; then
        print_info "GitOps interview skipped; keeping the GitOps configuration this install already records."
      else
        print_info "GitOps repository connection skipped. Scheduled fleet audits still run, keep their reports on the agent's volume and post to chat when something changed, but write no ledger issue or pull request without one."
      fi
    fi
  else
    if [ -n "$github_pem_path" ]; then
      github_pem_path="$(expand_tilde_path "$github_pem_path")"
    fi

    validate_non_interactive_minter_config "$github_app_id" "$github_pem_path" "$kms_keyring" "$kms_key" "$region" "$project_id" "$github_org" || exit 1
    # The same owner check as the interactive arm, which refuses here with no
    # one to ask (#3504).
    if [ -n "$github_app_id" ]; then
      confirm_minter_key_owner "$kms_keyring" "$kms_key" "$(derive_kms_location "$region")" "$project_id" "$cluster_name" || exit 1
    fi

    if [ -n "$github_app_id" ] && [ -n "$github_pem_path" ]; then
      local kms_loc existing_kms_ver=""
      kms_loc="$(derive_kms_location "$region")"
      existing_kms_ver="$(kms_key_enabled_version "$kms_key" "$kms_keyring" "$kms_loc" "$project_id" 2>/dev/null || echo "")"
      if [ -z "$existing_kms_ver" ]; then
        if ! command -v go >/dev/null 2>&1; then
          # Warning only, for the reason given on the interactive arm above:
          # step 8 runs before --dry-run and --generate-only exit.
          print_warning "Go toolchain ('go') is required to import the GitHub App private key into Cloud KMS via the Minty CLI; the installer will install it when the import runs."
        fi
      fi
    fi
  fi

  # 9. Agent Permissions & Sandbox Isolation Boundary
  print_step "9. Agent Security & Runtime Isolation Boundary"
  local permission_set="$PARAM_PERMISSION_SET"
  # Normalise and keep the normalised value, the way common.sh does. The gate
  # below normalises its own argument so that every spelling reaches the right
  # message, but it cannot fix the caller's variable -- and everything
  # downstream compares against the lowercase literal: the custom-roles check
  # and the over-reach warning just below, the exported PLATFORM_AGENT_*
  # pair, and terraform's case-sensitive contains() on permission_set. Passing
  # `Custom` through raw would clear the gate and then miss all four.
  permission_set=$(printf '%s' "$permission_set" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
  # require_supported_permission_set (installer_common.sh) is the one home for
  # the accepted vocabulary and for the explanation the removed admin bundle
  # gets -- a PLATFORM_AGENT_PERMISSION_SET carried in install.env or a CI
  # environment variable written before the removal lands here.
  require_supported_permission_set "$permission_set" || exit 1
  local custom_roles="${PARAM_CUSTOM_ROLES:-}"
  local scope_projects="${PARAM_SCOPE_PROJECTS:-}"
  local scope_folders="${PARAM_SCOPE_FOLDERS:-}"
  local scope_organizations="${PARAM_SCOPE_ORGANIZATIONS:-}"
  local scope_shared_vpc_hosts="${PARAM_SCOPE_SHARED_VPC_HOSTS:-}"
  local scope_metrics_scopes="${PARAM_SCOPE_METRICS_SCOPES:-}"
  local scope_max_projects="${PARAM_SCOPE_MAX_PROJECTS:-}"
  local scope_exclude_projects="${PARAM_SCOPE_EXCLUDE_PROJECTS:-}"
  local scope_exclude_clusters="${PARAM_SCOPE_EXCLUDE_CLUSTERS:-}"
  # This is the only place this rule runs: the installer library's copy went
  # with the numbered provision scripts that called it (#797).
  if [ "$permission_set" = "custom" ] && [ "$PARAM_NON_INTERACTIVE" = "true" ] && [ -z "$custom_roles" ]; then
    print_error "--permission-set=custom requires --custom-roles with at least one role."
    exit 1
  fi
  if [ "$permission_set" = "custom" ] && [ -n "$custom_roles" ]; then
    warn_on_overreaching_custom_roles "$custom_roles"
  fi
  # No `:-` fallback: resolve_shared_defaults already applied
  # DEFAULT_ENABLE_GVISOR with ${VAR-...}, which leaves `--enable-gvisor=` (set, but
  # empty) empty on purpose so the validator below rejects it instead of
  # silently reading it as the default.
  local enable_gvisor="$PARAM_ENABLE_GVISOR"
  if [[ ! "$enable_gvisor" =~ ^(true|false)$ ]]; then
    print_error "--enable-gvisor must be either true or false."
    exit 1
  fi
  # The cap's bounds are the CRD's; checked here, once installer_common.sh is
  # sourced (parse_args refuses only an empty value), and again by the tfvars
  # writer for a value install.env carries on the other front doors.
  require_scope_max_projects "$scope_max_projects" || exit 1
  if [[ ! "$PARAM_ENABLE_WEBUI" =~ ^(true|false)$ ]]; then
    print_error "--enable-hermes-dashboard must be either true or false."
    exit 1
  fi
  # The remaining --enable-* toggles are checked in parse_args, not here.
  # flag_bool_value extracts what they carry without checking it, and every
  # read below goes through is_truthy, where anything that is not "true" is
  # false -- so `--enable-slack=ture` would provision an install with Slack off
  # and say nothing. Checking them at the point they are parsed is what keeps
  # the check on the value a caller typed: by this line the same PARAM_* also
  # holds whatever install.env seeded, where True/yes/on are spellings the
  # documentation invites and is_truthy honours.
  validate_existing_cluster_opt_in_flags
  validate_gitops_forge_flags || exit 1
  # An agent that forgets every conversation is the worse default, so memory is
  # on unless it is turned off. The choice decides two things: whether the
  # harness keeps memory at all, and — when it does — whether that costs an
  # extra API server and Postgres database in the cluster. Nothing downstream
  # infers one from the other, so both are recorded.
  #
  # `file` is the default because it is what every install got before the
  # searchable store existed: an upgrade that says nothing about memory keeps
  # the store it already has, and no install grows a Postgres database it never
  # asked for. Enterprise deployments opt in with --memory=hindsight.
  local memory_mode="$PARAM_MEMORY"
  if [[ ! "$memory_mode" =~ ^(off|file|hindsight)$ ]]; then
    print_error "--memory must be one of: off, file, hindsight."
    exit 1
  fi
  if [ "$PARAM_NON_INTERACTIVE" != "true" ]; then
    # These are GCP IAM role bundles for the agent's GSA, nothing else. Kubernetes
    # RBAC stays read-only in every set, and the GitOps pull-request path works in
    # every set, so neither belongs in these labels. read-only leads because it is
    # the documented default and the only set that keeps writes to infrastructure
    # out at IAM; what its roles carry beyond reads (the Trace role's console
    # permissions) is on the canonical page, not restated in the label.
    # See docs/site/src/content/docs/reference/security-and-iam.md.
    # The "(Default)" tag follows the option enter keeps — the seeded one on a
    # re-run — for the reason the gVisor prompt below gives: a static tag on
    # option 1 contradicts what an empty answer does once a recorded setting
    # seeds the choice. The order stays fixed so the option numbers are stable.
    local perm_choice="" perm_tag_ro=" (Default)" perm_tag_custom=""
    if [ "$permission_set" = "custom" ]; then
      perm_choice="2"
      perm_tag_ro=""
      perm_tag_custom=" (Default)"
    fi
    prompt_menu "Select Platform Agent GCP IAM Permission Set:" \
      "read-only — auditing and observability: read roles, no write to infrastructure${perm_tag_ro}" \
      "custom — exactly the roles you list, no built-in bundle${perm_tag_custom}" \
      perm_choice

    case "$perm_choice" in
      1) permission_set="read-only" ;;
      2) permission_set="custom" ;;
    esac

    while [ "$permission_set" = "custom" ] && [ -z "$custom_roles" ]; do
      prompt_read "Custom GCP IAM Roles (space- or comma-separated)" custom_roles ""
      if [ -z "$custom_roles" ]; then
        # An empty custom list would only be rejected once the cluster and
        # operator are already provisioned; catch it at the prompt.
        print_error "The custom permission set needs at least one role, e.g. roles/container.viewer."
      fi
    done
    # Repeated rather than moved: the call above runs on the --custom-roles flag
    # path, which is decided before this prompt exists. An operator who runs
    # ./install.sh and types the roles in reaches only this one.
    if [ "$permission_set" = "custom" ] && [ -n "$custom_roles" ]; then
      warn_on_overreaching_custom_roles "$custom_roles"
    fi

    # prompt_menu answers an empty line with option 1, so the current value has
    # to be listed first — otherwise the "(Default)" label contradicts what a
    # bare Enter actually produces. The value reaching here is the sandbox
    # unless --enable-gvisor=false said otherwise, so the usual order is Yes first;
    # the else branch keeps an explicit --enable-gvisor=false from being re-enabled by
    # someone confirming the prompt. Option 2 is "the other one" either way.
    local gvisor_choice=""
    local gvisor_yes="Yes - gVisor Secure Kernel Sandbox (Hardened Workload Isolation)"
    local gvisor_no="No - Standard Container Runtime"
    local gvisor_prompt="Enable GKE Sandbox (gVisor) Runtime Isolation for Agent Workloads?"
    if [ "$enable_gvisor" = "true" ]; then
      prompt_menu "$gvisor_prompt" "${gvisor_yes} (Default)" "$gvisor_no" gvisor_choice
      if [ "$gvisor_choice" = "2" ]; then
        enable_gvisor="false"
        # The operator's own choice, as --enable-gvisor=false is: it confirms
        # the destroy of a live gVisor pool (run_lifecycle_apply).
        PARAM_ENABLE_GVISOR_EXPLICIT="true"
      fi
    else
      prompt_menu "$gvisor_prompt" "${gvisor_no} (Default)" "$gvisor_yes" gvisor_choice
      if [ "$gvisor_choice" = "2" ]; then
        enable_gvisor="true"
      else
        # "No" kept, with install.env (or a flag) already saying false: the
        # operator affirmed it at the prompt, which is the confirmation
        # guard_gvisor_pool_teardown names for a live pool.
        PARAM_ENABLE_GVISOR_EXPLICIT="true"
      fi
    fi

    # Ordered by the current value, as the gVisor prompt above is: the
    # "(Default)" tag, the enter key and the resulting value have to agree.
    # Every branch assigns, so either answer takes effect.
    local webui_yes="Yes - Enabled for local browser debugging (port 9119)"
    local webui_no="No - Disabled for reduced attack surface"
    local webui_prompt="Enable Hermes Web UI (Port 9119 Dashboard) for Agent Observability?"
    local webui_choice=""
    if is_truthy "$PARAM_ENABLE_WEBUI"; then
      prompt_menu "$webui_prompt" "${webui_yes} (Default)" "$webui_no" webui_choice
      if [ "$webui_choice" = "2" ]; then
        PARAM_ENABLE_WEBUI="false"
      else
        PARAM_ENABLE_WEBUI="true"
      fi
    else
      prompt_menu "$webui_prompt" "${webui_no} (Default)" "$webui_yes" webui_choice
      if [ "$webui_choice" = "2" ]; then
        PARAM_ENABLE_WEBUI="true"
      else
        PARAM_ENABLE_WEBUI="false"
      fi
    fi

    # The two stores differ in what they cost to run and in how far they scale,
    # and the label says which so the choice can be made without reading a design
    # doc: the file store adds no services but is loaded into the model's context
    # whole on every turn, so it is bounded by the window; Hindsight retrieves only
    # what a question needs, at the price of an API server and a database.
    #
    # The file store is listed first because it is the one an install should get
    # for saying nothing — it is what installs got before the searchable store
    # existed, and it is the only option that adds no services to the cluster.
    # An install that already chose otherwise seeds its own option below, so
    # "saying nothing" on a re-run means keeping what is there, not taking the
    # first entry, so that omitting --memory cannot delete a Hindsight
    # deployment.
    # The "(Default)" tag follows the option enter keeps, like the permission-set
    # prompt above: on a re-run that seeded hindsight or off, a static tag on the
    # file store would claim enter does something it does not. The order stays
    # fixed so the option numbers are stable.
    local memory_choice="" mem_tag_file="" mem_tag_hind="" mem_tag_off=""
    case "$memory_mode" in
      file) memory_choice="1" ;;
      hindsight) memory_choice="2" ;;
      off) memory_choice="3" ;;
    esac
    local memory_seed_choice="$memory_choice"
    case "$memory_choice" in
      2) mem_tag_hind=" (Default)" ;;
      3) mem_tag_off=" (Default)" ;;
      *) mem_tag_file=" (Default)" ;;
    esac
    prompt_menu "Should the agent remember things between conversations?" \
      "Files on the agent's own disk${mem_tag_file} - For small or personal deployments. Per-user Markdown, no extra services to run, does not scale past a few pages" \
      "Searchable store${mem_tag_hind} - For enterprise deployments. Ranked recall that scales, deploys Hindsight (API + Postgres) into the cluster" \
      "No${mem_tag_off} - Nothing is retained once a session ends" \
      memory_choice

    # Every branch assigns, rather than letting option 1 fall through to
    # --memory=: an answer given at the prompt is the more recent instruction of
    # the two, and the permission-set and gVisor prompts above already work this way.
    case "$memory_choice" in
      1) memory_mode="file" ;;
      2) memory_mode="hindsight" ;;
      3) memory_mode="off" ;;
    esac
    # Not unconditional, which is what it used to be. When nothing stated a
    # memory mode, resolve_shared_defaults has already put DEFAULT_MEMORY
    # (`file`) into PARAM_MEMORY, so the seed above is 1 and the "(Default)" tag
    # sits on the file store because of a project-wide default, not because this
    # install chose it. prompt_menu returns that same 1 for a bare enter, so
    # marking it explicit turns "the operator said nothing" into "the operator
    # chose file" -- and that skips live_hindsight_state in the generator, which
    # is the whole of what stands between a Hindsight install whose install.env
    # predates the MEMORY key and an apply that deletes hindsight-postgresql and
    # its database. That is the population the retirement of vars.sh created:
    # before it, a pre-0.4.0 checkout seeded this prompt on option 2 from the
    # MEMORY_PROVIDER that file carried, so enter kept Hindsight.
    #
    # Moving off the seeded option is a statement, and so is an install.env or
    # --memory that set PARAM_MEMORY_EXPLICIT before the interview. What is left
    # -- accepting the seed when nothing seeded it -- is deliberately read as
    # "no answer" and handed to the probe. A typed "1" is indistinguishable from
    # enter here (prompt_menu returns the number either way), so it is read the
    # same: on a cluster running Hindsight the generator then preserves it and
    # says so, and the pre-flight summary shows the store the apply will keep
    # before anything is applied. Losing an argument with the operator that way
    # costs one re-run with --memory=file; losing it the other way costs the
    # database.
    if [ "$PARAM_MEMORY_EXPLICIT" = "true" ] || [ "$memory_choice" != "$memory_seed_choice" ]; then
      PARAM_MEMORY_EXPLICIT="true"
    fi
    prompt_stockout_investigator "$google_chat_enabled" "$google_chat_home_channel" "$slack_enabled" "$slack_home_channel" "$project_id"
  fi

  # bootstrap_install_env_file records PARAM_MEMORY, not this local, so the
  # answer has to travel back. Without it bootstrap_install_env_file would
  # record MEMORY=file for an install that chose Hindsight, and the next run
  # would tear down what this one built.
  PARAM_MEMORY="$memory_mode"

  # MEMORY_PROVIDER carries the whole choice — including "no memory at all",
  # which is what `none` means. Everything downstream reads it and nothing else:
  # provisioning step 13 deploys Hindsight only for a Hindsight-backed provider,
  # the specialist overlay blanks anything that cannot be made read-only, and the
  # entrypoint gates the one-way file import the same way.
  #
  # MEMORY_ENABLED is a different switch and stays false. It turns on Hermes'
  # *built-in* MEMORY.md/USER.md, which has no per-user scoping and would sit
  # alongside whichever provider is chosen — two competing stores in front of one
  # agent. Every provider here replaces it rather than supplementing it. Nothing
  # about memory keys off this flag, so an upgrade cannot read a false left in an
  # old install.env as "this install wanted no memory".
  #
  # `none` rather than an empty string: the choice has to survive the trip
  # through the CR, and an absent provider takes the CRD default. The operator
  # translates `none` back to Hermes' own spelling when it renders config.yaml.
  #
  # `multiuser_memory` is the default provider everywhere it is named with no
  # install to ask (the CRD default, install.defaults.env, and both profiles'
  # config.yaml),
  # and `file` is what an install that says nothing about memory gets — the same
  # store those installs already had before the searchable one existed.
  # When PARAM_MEMORY_EXPLICIT is false (--non-interactive with neither
  # install.env nor --memory), leave MEMORY_PROVIDER empty when calling
  # write_tfvars_from_state so the generator can preserve a live Hindsight
  # deployment on an existing cluster before falling back to multiuser_memory.
  local memory_enabled="false"
  local memory_provider=""
  if [ "$PARAM_MEMORY_EXPLICIT" = "true" ]; then
    memory_provider="$(memory_provider_from_mode "$memory_mode")"
    [ -n "$memory_provider" ] || memory_provider="$DEFAULT_MEMORY_PROVIDER"
  fi

  print_step "10. Resolving Install Configuration"
  local registry_prefix="${PARAM_REGISTRY_PREFIX%/}"
  if [ -z "$registry_prefix" ] || [[ "$registry_prefix" == *"://"* ]]; then
    print_error "--registry-prefix must be a non-empty registry path without a URL scheme."
    exit 1
  fi
  # Empty is the default and means "upstream", so only the scheme is rejected.
  local third_party_registry_prefix="${PARAM_THIRD_PARTY_REGISTRY_PREFIX%/}"
  if [[ "$third_party_registry_prefix" == *"://"* ]]; then
    print_error "--third-party-registry-prefix must be a registry path without a URL scheme."
    exit 1
  fi

  # Whatever the loaded configuration carries, and nothing invented here. When
  # it carries none, write_tfvars_from_state tries the live Secret first and
  # mints one only if that fails — see KUBE_AGENTS_GENERATE_API_SERVER_KEY,
  # exported below. Generating one here instead would replace the live Secret
  # on every re-run and restart the pods holding it.
  local api_server_key="${API_SERVER_KEY:-}"

  # Straight into the environment, which is where write_tfvars_from_state and
  # the TF_VAR_* handoff read from. Nothing is persisted here: install.env is
  # an input, and a file that is both read as configuration and written as
  # findings has two answers for one question.
  #
  # Four values are deliberately absent, because they are derived and a stored
  # copy can only disagree with the live answer.
  # PROJECT_NUMBER comes from `gcloud projects describe` and KMS_LOCATION from
  # derive_kms_location, both re-run every time they are needed; the effective
  # CLUSTER_MODE and create_cluster come from the generator's own probe of the
  # live cluster. NO_CONFIRM is gone too: it is a property of this invocation,
  # set by -y/--non-interactive, not configuration to inherit.
  export PROJECT_ID="$project_id"
  export PROJECT_NUMBER="$project_number"
  export CLUSTER_NAME="$cluster_name"
  export CLUSTER_MODE="$cluster_mode"
  export REGION="$region"
  export ENABLE_GVISOR="$enable_gvisor"
  # The generator emits it into terraform.tfvars, where the gke-cluster
  # module's postcondition reads it, defaulting the line to false itself.
  # Exported only when a flag or install.env set it: the prompt gates read
  # ${PARAM_...:-${ACCEPT_NO_NETWORK_POLICY:-}}, so an unconditional "false"
  # here would count as an answer and silence the three-way prompt on every
  # interactive run.
  if [ -n "${PARAM_ACCEPT_NO_NETWORK_POLICY:-}" ]; then
    export ACCEPT_NO_NETWORK_POLICY="$PARAM_ACCEPT_NO_NETWORK_POLICY"
  fi
  # No GVISOR_POOL_NAME, and no ENABLE_CALENDAR_MODE_ADVICE for the same
  # reason. Neither has a flag or an interview question, so anything
  # exported here would be a constant written over whatever install.env says --
  # the generator already applies DEFAULT_GVISOR_POOL_NAME when nothing sets it,
  # which leaves the operator's value free to win.
  #
  # ENABLE_GKE_BACKUP_PLAN used to be kept out for that same reason. It has a
  # flag now, so it is exported when something chose -- the flag, or install.env,
  # which seeds PARAM_ENABLE_GKE_BACKUP_PLAN. Empty still means nobody chose, and
  # the generator's DEFAULT_ENABLE_GKE_BACKUP_PLAN decides as it did before.
  if [ -n "${PARAM_ENABLE_GKE_BACKUP_PLAN:-}" ]; then
    export ENABLE_GKE_BACKUP_PLAN="$PARAM_ENABLE_GKE_BACKUP_PLAN"
  fi
  if [ -n "${PARAM_DISALLOW_SECRETS_READ:-}" ]; then
    export DISALLOW_SECRETS_READ="$PARAM_DISALLOW_SECRETS_READ"
  fi
  export MODEL_PROVIDER="$model_provider"
  export MODEL_DEFAULT_NAME="$model_default_name"
  export MODEL_MAX_TOKENS="$model_max_tokens"
  export LITELLM_REDACTION_ENABLED="$redaction_enabled"
  export LITELLM_REDACTION_IP_ACTION="$redaction_ip_action"
  export LITELLM_REDACTION_IP_ALLOW_CIDRS="$PARAM_LITELLM_REDACTION_IP_ALLOW_CIDRS"
  export VERTEX_PROJECT_ID="$vertex_project_id"
  export VERTEX_LOCATION="$vertex_location"
  export VERTEX_MANAGE_SERVING_PROJECT="$vertex_manage_serving_project"
  export GEMINI_API_KEY="$gemini_api_key"
  export OPENAI_API_KEY="$openai_api_key"
  export ANTHROPIC_API_KEY="$anthropic_api_key"
  export OPENAI_COMPATIBLE_API_BASE="$openai_compatible_api_base"
  export OPENAI_COMPATIBLE_TARGET_PORT="$openai_compatible_target_port"
  export OPENAI_COMPATIBLE_EGRESS_CIDRS="$openai_compatible_egress_cidrs"
  export OPENAI_COMPATIBLE_CA_SECRET_NAME="$openai_compatible_ca_secret_name"
  export OPENAI_COMPATIBLE_API_KEY="$openai_compatible_api_key"
  export LITELLM_ENV_SECRET_NAME="$litellm_env_secret_name"
  export ALLOWED_USERS="$allowed_users"
  export CHAT_PROJECT_ID="$chat_project_id"
  export CHAT_MANAGE_PROJECT="$chat_manage_project"
  export CHAT_TOPIC_NAME="$chat_topic_name"
  export CHAT_SUB_NAME="$chat_sub_name"
  export GOOGLE_CHAT_ENABLED="$google_chat_enabled"
  export GOOGLE_CHAT_HOME_CHANNEL="$google_chat_home_channel"
  export GOOGLE_CHAT_HOME_CHANNEL_POLICY="$google_chat_home_channel_policy"
  export GOOGLE_CHAT_MODE="$google_chat_mode"
  export SLACK_ENABLED="$slack_enabled"
  export SLACK_BOT_TOKEN="$slack_bot_token"
  export SLACK_APP_TOKEN="$slack_app_token"
  export SLACK_ALLOWED_USERS="$slack_allowed_users"
  export SLACK_HOME_CHANNEL="$slack_home_channel"
  export SLACK_HOME_CHANNEL_NAME="$slack_home_channel_name"
  export SLACK_HOME_CHANNEL_POLICY="$slack_home_channel_policy"
  export API_SERVER_KEY="$api_server_key"
  export PLATFORM_AGENT_PERMISSION_SET="$permission_set"
  export PLATFORM_AGENT_CUSTOM_ROLES="$custom_roles"
  export SCOPE_PROJECTS="$scope_projects"
  export SCOPE_FOLDERS="$scope_folders"
  export SCOPE_ORGANIZATIONS="$scope_organizations"
  export SCOPE_SHARED_VPC_HOSTS="$scope_shared_vpc_hosts"
  export SCOPE_METRICS_SCOPES="$scope_metrics_scopes"
  export SCOPE_MAX_PROJECTS="$scope_max_projects"
  export SCOPE_EXCLUDE_PROJECTS="$scope_exclude_projects"
  export SCOPE_EXCLUDE_CLUSTERS="$scope_exclude_clusters"
  export SCOPED_SA_POOL_ENABLED="$scoped_sa_pool_enabled"
  export SCOPED_SA_POOL_MAX_ACCOUNTS="$scoped_sa_pool_max_accounts"
  export GITOPS_ORG="$github_org"
  export GITOPS_REPO="$github_repo"
  export GITOPS_FORGE="$PARAM_GITOPS_FORGE"
  export GITOPS_HOST="$PARAM_GITOPS_HOST"
  export GITLAB_TOKEN_SECRET="$PARAM_GITLAB_TOKEN_SECRET"
  export GITOPS_CA_SECRET="$PARAM_GITOPS_CA_SECRET"
  export GITOPS_IDENTITY="${PARAM_GITOPS_IDENTITY:-}"
  # One release of overlap: the agent runtime and the chart still speak
  # GITHUB_*, and normalize_gitops_repo_vars keeps them equal to the GITOPS_*
  # values rather than letting them be a second source of truth.
  normalize_gitops_repo_vars
  export GITHUB_APP_ID="$github_app_id"
  export KMS_KEYRING="$kms_keyring"
  export KMS_KEY="$kms_key"
  export GITHUB_PEM_PATH="$github_pem_path"
  export MEMORY_ENABLED="$memory_enabled"
  export MEMORY_PROVIDER="$memory_provider"
  export USER_PROFILE_ENABLED="$PARAM_USER_PROFILE_ENABLED"
  export HERMES_DASHBOARD_ENABLED="$PARAM_ENABLE_WEBUI"
  # Conditional, like ENABLE_DRIFT_DETECTOR below: a run that did not say
  # leaves the recorded value (or, with none, the default) to the generator.
  if [ -n "${PARAM_ENABLE_WEB_CONSOLE:-}" ]; then
    export WEB_CONSOLE_ENABLED="$PARAM_ENABLE_WEB_CONSOLE"
  fi
  if [ -n "${PARAM_PLATFORM_AGENT_SIZING_PROFILE:-}" ]; then
    export PLATFORM_AGENT_SIZING_PROFILE="$PARAM_PLATFORM_AGENT_SIZING_PROFILE"
  fi
  export REGISTRY_PREFIX="$registry_prefix"
  export ENABLE_PUBSUB_PLATFORM="$PARAM_ENABLE_PUBSUB_PLATFORM"
  # Conditional, like ENABLE_DRIFT_DETECTOR below: a run that did not say
  # leaves the recorded value (or, with none, the default) to the generator.
  if [ -n "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR:-}" ]; then
    export ENABLE_STOCKOUT_INVESTIGATOR="$PARAM_ENABLE_STOCKOUT_INVESTIGATOR"
  fi
  # Conditional, like ENABLE_GKE_BACKUP_PLAN above and for the same reason:
  # resolve_shared_defaults leaves this PARAM empty when nothing chose, so an
  # unconditional export would write an empty value over whatever install.env
  # said. The generator's DEFAULT_ENABLE_DRIFT_DETECTOR decides when it is.
  if [ -n "${PARAM_ENABLE_DRIFT_DETECTOR:-}" ]; then
    export ENABLE_DRIFT_DETECTOR="$PARAM_ENABLE_DRIFT_DETECTOR"
  fi
  # Exported only when asked for, the way it was only ever persisted when asked
  # for: an empty value here is an override the installer never took a flag
  # for, turning "leave the third-party images upstream" from a default into an
  # instruction.
  if [ -n "$third_party_registry_prefix" ]; then
    export THIRD_PARTY_REGISTRY_PREFIX="$third_party_registry_prefix"
  fi
  # No *_IMAGE variables. The operator reads OPERATOR_IMAGE and
  # PLATFORM_AGENT_IMAGE from its own pod environment, where the chart sets both
  # from values.yaml. The images this install pulls are decided by
  # REGISTRY_PREFIX above and the image_tag the tfvars generator writes.

  local tfvars_file
  tfvars_file="$(tf_compose_dir "$repo_dir")/terraform.tfvars"
  # install.sh is the one front door allowed to mint an API_SERVER_KEY, and only
  # after the generator has tried the live Secret. upgrade.sh and uninstall.sh
  # leave this unset so an unfindable key stays an error for them.
  #
  # KUBE_AGENTS_REQUIRE_MEMORY_ANSWER: "could not tell whether the cluster runs
  # Hindsight" has to stop this run rather than fall through to multiuser_memory
  # and let an apply delete the database. Unconditional, including under
  # --dry-run and --generate-only, because both of those write this same
  # tfvars_file in the real composition directory and --generate-only exists
  # precisely to hand it to `lifecycle.sh apply` -- so a guess here is applied
  # either way, just later and by someone who did not see the run that made it.
  # That is why this does not take the warn-under---dry-run shape the coordinate
  # checks use: those refuse before writing anything.
  #
  # Only reachable when nothing stated a memory mode -- PARAM_MEMORY_EXPLICIT is
  # false, which left MEMORY_PROVIDER empty above -- and never on a cluster that
  # does not exist yet. uninstall.sh deliberately does not opt in.
  KUBE_AGENTS_GENERATE_API_SERVER_KEY=true \
    KUBE_AGENTS_REQUIRE_MEMORY_ANSWER=true \
    KUBE_AGENTS_REQUIRE_SECRET_ANSWER=true \
    write_tfvars_from_state "$tfvars_file" "$image_tag"
  if [ "$PARAM_MEMORY_EXPLICIT" != "true" ]; then
    memory_provider="${MEMORY_PROVIDER:-$DEFAULT_MEMORY_PROVIDER}"
    export MEMORY_PROVIDER="$memory_provider"
    if [ "$memory_provider" = "kube_agents_memory" ]; then
      memory_mode="hindsight"
      PARAM_MEMORY="hindsight"
    fi
  fi
  # After the generator, because its Secret-recovery loop is the thing that can
  # still supply the tokens; before the apply, because a relay without them
  # CrashLoops.
  require_slack_tokens_after_recovery
  # Again on the exported keys, for a bot token the generator recovered from
  # the live Secret (refuse_slack_gateway_settings). Still before
  # install.env and the apply. The tfvars just written render the refused
  # settings, so a refusal removes them: --generate-only hands that file to
  # lifecycle.sh apply. A --dry-run warns instead.
  if [ "$PARAM_DRY_RUN" = "true" ]; then
    refuse_slack_gateway_settings_from_env flags "$SCOPE_CHECK_MODE_WARN"
  elif ! refuse_slack_gateway_settings_from_env flags; then
    rm -f "$tfvars_file"
    print_info "Removed ${tfvars_file}, which carried the refused settings, so nothing applies it."
    exit 1
  fi
  # A chat backend the gateway holds with no home channel (#3320): a
  # warning, never a refusal, repeated at the end of the run.
  warn_gateway_home_channel_unset_from_env flags
  print_success "Terraform input saved to: $tfvars_file"

  # Before the summary, the confirmation and the dry-run exit alike: a
  # service account the apply would 409 on is something to know before
  # answering "proceed", and it costs a describe per account. Read-only.
  check_service_account_ownership || exit 1
  # For the same reason, and only for a run that will apply: the apply renders
  # spec.scope from the keys over the live PlatformAgent, and a scope it
  # carries that neither the release record nor the keys account for is
  # refused here, before the operator confirms, the App key is imported or an
  # adopted cluster is changed, rather than replaced. The context is fetched
  # here because the generator fetches one only for an adoption; a fetch that
  # does not land is the check's own refusal. A first install has no cluster
  # yet and skips this.
  if [ "${TFVARS_CLUSTER_EXISTS:-false}" = "true" ] && [ "$PARAM_DRY_RUN" != "true" ] && [ "$PARAM_GENERATE_ONLY" != "true" ]; then
    GKE_DNS_ENDPOINT_FLAG=""
    gke_dns_endpoint_flag "$cluster_name" "$region" "$project_id" || true
    # shellcheck disable=SC2086
    gcloud container clusters get-credentials "$cluster_name" --location "$region" \
      --project "$project_id" $GKE_DNS_ENDPOINT_FLAG >/dev/null 2>&1 || true
    isolate_kubeconfig || true
    refuse_apply_over_undeclared_scope "${NAMESPACE:-$DEFAULT_NAMESPACE}" || exit 1
  fi
  # A live GitHub minter this render would destroy (#3075): an install.env
  # without the GitOps keys, and a run without the flags, renders GitOps off.
  # Over a minter this install did not make, the check guards the GitOps
  # repository and the chart minter's names instead.
  # Refused for a run that applies and for --generate-only, which hands its
  # tfvars to lifecycle.sh apply (as the Slack check treats it); --dry-run
  # warns. The context is the one the gate above fetched where it ran; without
  # one, a preview says the check did not run.
  if [ "${TFVARS_CLUSTER_EXISTS:-false}" = "true" ]; then
    if [ "$PARAM_DRY_RUN" != "true" ]; then
      if ! refuse_apply_dropping_live_gitops "${NAMESPACE:-$DEFAULT_NAMESPACE}" "$INSTALL_ENV_FILE"; then
        # The tfvars just written are the ones the check refused;
        # --generate-only would hand them to lifecycle.sh apply, so they go.
        rm -f "$tfvars_file"
        print_info "Removed ${tfvars_file}, which the check above refused, so nothing applies it."
        exit 1
      fi
    else
      refuse_apply_dropping_live_gitops "${NAMESPACE:-$DEFAULT_NAMESPACE}" "$INSTALL_ENV_FILE" "$SCOPE_CHECK_MODE_WARN"
    fi
  fi
  # A declared folder or organisation is bound by the apply with this
  # identity, in the container itself, and turns on the Asset API in the host
  # project; both are checked before anything is applied, first install
  # included, so a container this identity cannot bind or an organisation
  # policy that forbids the API stops the run rather than failing it partway.
  # The mode follows the route: a run that will apply is refused, a run that
  # hands the apply to lifecycle.sh only warns, because that apply often runs
  # later as a CI or platform identity and the credentials probed here are the
  # ones at the keyboard. Here the route is known for --generate-only and -y;
  # an interactive run learns it at the (Y/n/g) prompt below and is checked
  # there, so the g answer is the same choice as the flag.
  # The sink preflight follows the same route: the apply creates a drift
  # audit-log sink in each project the scope lists with the same identity.
  if [ "$PARAM_DRY_RUN" != "true" ]; then
    if [ "$PARAM_GENERATE_ONLY" = "true" ]; then
      check_scope_container_access "$SCOPE_CHECK_MODE_WARN"
      check_scope_export_sink_access "$SCOPE_CHECK_MODE_WARN"
    elif [ "$PARAM_NON_INTERACTIVE" = "true" ]; then
      check_scope_container_access || exit 1
      check_scope_export_sink_access || exit 1
    fi
  fi

  # Prompt for opt-ins on existing cluster mutations before the summary
  # checkpoint -- and before install.env is written, so an answer given here
  # is recorded there.
  if [ "${TFVARS_CREATE_CLUSTER:-true}" = "false" ]; then
    prompt_existing_cluster_opt_ins "$project_id" "$cluster_name" "$region"
    settle_network_policy_acceptance "$project_id" "$cluster_name" "$region" "$tfvars_file" "$image_tag"
  fi

  # Scan visible clusters in scope to report runtime/host/storage sizing
  # guidance and size new fleet Standard node pools before writing install.env.
  local sizing_include_cr="false" sizing_is_create_cluster="true"
  if [ "${TFVARS_CLUSTER_EXISTS:-false}" = "true" ]; then
    sizing_include_cr="true"
    sizing_is_create_cluster="false"
  fi
  if declare -F scan_visible_clusters_in_scope >/dev/null; then
    scan_visible_clusters_in_scope "$project_id" "$sizing_include_cr"
  fi
  local configured_runtime_profile="${PLATFORM_AGENT_SIZING_PROFILE:-${DEFAULT_PLATFORM_AGENT_SIZING_PROFILE:-$INSTALL_SIZING_PROFILE_DEFAULT}}"
  if [ "${TFVARS_CLUSTER_EXISTS:-false}" != "true" ] && \
     [ "${TFVARS_CREATE_CLUSTER:-true}" = "true" ] && \
     [ "${TFVARS_CLUSTER_MODE:-$cluster_mode}" = "$INSTALL_GKE_CLUSTER_MODE_STANDARD" ] && \
     { [ "$configured_runtime_profile" = "$INSTALL_SIZING_PROFILE_DEFAULT" ] || [ "$configured_runtime_profile" = "$INSTALL_GKE_SIZING_PROFILE_FLEET" ]; } && \
     [ -n "${SIZING_SCAN_CLUSTER_COUNT:-}" ] && \
     [ "${SIZING_SCAN_CLUSTER_COUNT}" -ge "${SIZING_FLEET_CLUSTER_THRESHOLD:-$INSTALL_DEFAULT_SIZING_FLEET_CLUSTER_THRESHOLD}" ] && \
     [ -z "${TF_VAR_sizing_profile:-}" ] && \
     ! install_env_records_key "${INSTALL_ENV_FILE:-}" TF_VAR_sizing_profile && \
     [ -z "${TF_VAR_standard_machine_type:-}" ]; then
    if [ "${PARAM_DRY_RUN:-false}" != "true" ] && [ -n "${INSTALL_ENV_FILE:-}" ] && [ -f "$INSTALL_ENV_FILE" ] && [ ! -w "$INSTALL_ENV_FILE" ]; then
      if [ -n "${tfvars_file:-}" ]; then
        rm -f "$tfvars_file"
      fi
      print_error "${INSTALL_ENV_FILE} assigns no TF_VAR_sizing_profile, which this run would record there, and it is not writable."
      print_info "Make it writable, or add TF_VAR_sizing_profile=${INSTALL_GKE_SIZING_PROFILE_FLEET} to it yourself, and re-run."
      exit 1
    fi
    local fleet_nodes_chosen="false"
    if [ "$PARAM_NON_INTERACTIVE" = "true" ] || [ "$PARAM_DRY_RUN" = "true" ] || ! has_controlling_tty; then
      fleet_nodes_chosen="true"
      export TF_VAR_sizing_profile="$INSTALL_GKE_SIZING_PROFILE_FLEET"
      print_info "Setting TF_VAR_sizing_profile=${INSTALL_GKE_SIZING_PROFILE_FLEET} for this new Standard cluster (${SIZING_SCAN_CLUSTER_COUNT} clusters in scope require >= 8 vCPU nodes for the fleet broker's 4 vCPU request)."
    else
      local sizing_prompt_ans=""
      prompt_read "Set TF_VAR_sizing_profile=${INSTALL_GKE_SIZING_PROFILE_FLEET} for the new Standard node pools (${SIZING_SCAN_CLUSTER_COUNT} clusters detected; fits 4 vCPU fleet broker)? (Y/n)" sizing_prompt_ans "y"
      case "$sizing_prompt_ans" in
        [Yy]|[Yy][Ee][Ss])
          fleet_nodes_chosen="true"
          export TF_VAR_sizing_profile="$INSTALL_GKE_SIZING_PROFILE_FLEET"
          print_success "Set TF_VAR_sizing_profile=${INSTALL_GKE_SIZING_PROFILE_FLEET} for the new Standard cluster."
          ;;
        *)
          print_warning "Leaving Standard node pools at default machine types; set TF_VAR_sizing_profile=${INSTALL_GKE_SIZING_PROFILE_FLEET} before applying if needed."
          ;;
      esac
    fi
    if [ "$fleet_nodes_chosen" = "true" ] && [ "${PARAM_DRY_RUN:-false}" != "true" ] && [ -n "${INSTALL_ENV_FILE:-}" ] && [ -f "$INSTALL_ENV_FILE" ]; then
      case " ${INSTALL_ENV_KEYS_TO_RECORD} " in
        *" TF_VAR_sizing_profile "*) ;;
        *) INSTALL_ENV_KEYS_TO_RECORD="${INSTALL_ENV_KEYS_TO_RECORD:+${INSTALL_ENV_KEYS_TO_RECORD} }TF_VAR_sizing_profile" ;;
      esac
    fi
  fi
  if declare -F report_cluster_sizing_guidance >/dev/null; then
    report_cluster_sizing_guidance "$SIZING_SCAN_CONTEXT_INSTALL" "$project_id" "${TFVARS_CLUSTER_MODE:-$cluster_mode}" "$sizing_is_create_cluster" "$SIZING_SCAN_SKIP_FLAG"
  fi

  # Written once, and only when there is nothing there. The probed cluster
  # shape is deliberately NOT recorded: a file that is read as configuration
  # and also written as findings has two answers for one question. The probe is
  # authoritative on every run regardless of what the file says, which is what
  # stops a hand-written CLUSTER_MODE=standard from planning a live Autopilot
  # cluster's replacement.
  bootstrap_install_env_file "$INSTALL_ENV_FILE" "$image_tag"

  # Pre-Flight Summary & Final Confirmation Checkpoint
  print_step "11. Pre-Flight Configuration Summary"
  echo -e "${C_CYAN}${C_BOLD}"
  draw_separator
  echo -e "${C_RESET}${C_BOLD}Please review your selections before provisioning begins:${C_RESET}"
  echo -e "  • ${C_CYAN}GCP Target Project:${C_RESET} ${C_BOLD}${project_id}${C_RESET} (Project Number: ${project_number:-unknown})"
  # The generator's answer, not the interview's: on an existing cluster it
  # probed the live shape and the flag had no say.
  echo -e "  • ${C_CYAN}GKE Cluster:${C_RESET} ${C_BOLD}${cluster_name}${C_RESET} (${region}, GKE $(cluster_mode_label "${TFVARS_CLUSTER_MODE:-$cluster_mode}"))"
  if [ "${TFVARS_CREATE_CLUSTER:-true}" = "false" ]; then
    echo -e "  • ${C_CYAN}Existing Cluster Mutations (Adoption):${C_RESET}"
    summarize_existing_cluster_mutations "$project_id" "$cluster_name" "$region" "$enable_gvisor"
  fi
  echo -e "  • ${C_CYAN}gVisor Sandbox Isolation:${C_RESET} ${enable_gvisor}"
  echo -e "  • ${C_CYAN}AI Model Provider:${C_RESET} ${model_provider} (${model_default_name})"
  if [ "$model_provider" = "vertex_ai" ]; then
    echo -e "  • ${C_CYAN}Vertex AI Endpoint:${C_RESET} projects/${vertex_project_id}/locations/${vertex_location}"
  elif [ "$model_provider" = "openai_compatible" ]; then
    echo -e "  • ${C_CYAN}OpenAI-compatible Server:${C_RESET} ${openai_compatible_api_base}"
  fi
  if [ -n "$litellm_env_secret_name" ]; then
    echo -e "  • ${C_CYAN}Gateway Credentials Secret:${C_RESET} ${litellm_env_secret_name}"
  fi
  echo -e "  • ${C_CYAN}Permission Boundary:${C_RESET} ${permission_set}"
  echo -e "  • ${C_CYAN}Long-Term Memory:${C_RESET} ${memory_mode}"
  if is_truthy "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR:-$DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR}"; then
    echo -e "  • ${C_CYAN}GKE Stockout Investigator:${C_RESET} Enabled (Pub/Sub adapter + noScaleUp sink)"
  else
    echo -e "  • ${C_CYAN}GKE Stockout Investigator:${C_RESET} Disabled (enable later with --enable-stockout-investigator, ENABLE_STOCKOUT_INVESTIGATOR=true in install.env, or ./install.sh --menu)"
  fi
  # Only shown for a mirrored install: on a default one both lines restate the
  # defaults. The second line is the one worth seeing before confirming, because
  # a mirror that covers only the first-party images fails at cert-manager, with
  # the cluster already built.
  if [ "$registry_prefix" != "$DEFAULT_REGISTRY_PREFIX" ] || [ -n "$third_party_registry_prefix" ]; then
    echo -e "  • ${C_CYAN}Container Registry:${C_RESET} ${registry_prefix}"
    echo -e "  • ${C_CYAN}Third-Party Images:${C_RESET} ${third_party_registry_prefix:-upstream registries (quay.io, ghcr.io, docker.io)}"
  fi
  if gitops_forge_uses_token "${PARAM_GITOPS_FORGE:-github}" && [ -n "$github_repo" ]; then
    echo -e "  • ${C_CYAN}GitOps Infrastructure Repo:${C_RESET} $(GITOPS_FORGE="$PARAM_GITOPS_FORGE" GITOPS_HOST="$PARAM_GITOPS_HOST" GITOPS_REPO="$github_repo" gitops_repo_url) ($(gitops_forge_label "$PARAM_GITOPS_FORGE"); token in Secret ${PARAM_GITLAB_TOKEN_SECRET})"
  elif [ -n "$github_org" ] && [ -n "$github_repo" ]; then
    if [ -n "${PARAM_GITOPS_HOST:-}" ]; then
      echo -e "  • ${C_CYAN}GitOps Infrastructure Repo:${C_RESET} https://${PARAM_GITOPS_HOST}/${github_org}/${github_repo} (GitHub Enterprise Server${PARAM_GITOPS_CA_SECRET:+; CA in Secret ${PARAM_GITOPS_CA_SECRET}})"
    else
      echo -e "  • ${C_CYAN}GitOps Infrastructure Repo:${C_RESET} https://github.com/${github_org}/${github_repo}"
    fi
  fi
  # What the release asks of the cluster and what that costs at list price,
  # rendered from the chart's own template over the tfvars just written, so
  # the figures are the ones the chart's notes carry for the values the
  # generator wrote (extra_helm_values is outside the render, and the helper
  # says so when one is set). The apply goes through Terraform, which shows
  # no notes, so this is where the front door prints them; `helm get notes`
  # does after the apply. On the dry run too: the number is the point of
  # previewing.
  local summary_sizing_profile="${PLATFORM_AGENT_SIZING_PROFILE:-${DEFAULT_PLATFORM_AGENT_SIZING_PROFILE:-$INSTALL_SIZING_PROFILE_DEFAULT}}"
  if [ -n "${SIZING_SCAN_CLUSTER_COUNT:-}" ]; then
    echo -e "  • ${C_CYAN}Runtime Sizing Profile:${C_RESET} ${summary_sizing_profile} (${SIZING_SCAN_CLUSTER_COUNT} cluster(s) in scope -> recommended '${SIZING_SCAN_TIER}')"
  else
    echo -e "  • ${C_CYAN}Runtime Sizing Profile:${C_RESET} ${summary_sizing_profile}"
  fi
  echo -e "  • ${C_CYAN}Cluster Footprint & Modeled Cost:${C_RESET}"
  print_footprint_summary "$repo_dir" "$tfvars_file"
  echo -e "${C_CYAN}${C_BOLD}"
  draw_separator
  echo -e "${C_RESET}"

  if [ "$PARAM_DRY_RUN" = "true" ]; then
    # A real resource preview, not just a config write: validate always, and
    # plan when Application Default Credentials exist. Local state only —
    # a dry run must not create the state bucket.
    print_info "Dry-run: validating the Terraform configuration (local state; nothing is created)."
    (
      cd "$(tf_compose_dir "$repo_dir")"
      # Before terraform first reads the configuration; the plan further down
      # runs in this same directory and nothing between the two writes them.
      drop_stale_import_overrides
      local tf_log=""
      tf_log="$(mktemp -t kube-agents-tf-validate.XXXXXX)"
      local rc=0
      run_with_spinner "Validating Terraform configuration" "$tf_log" validate_tf_config || rc=$?
      if [ "$rc" -eq 0 ]; then
        print_success "Terraform configuration is valid."
        rm -f -- "$tf_log"
      else
        # Only the spinner branch withheld the output; the non-TTY branch already
        # streamed it through tee, where repeating it doubles the log. The two
        # messages differ so the non-TTY one does not end on a colon promising
        # output that never follows. An `if` rather than `[ -t 1 ] &&`, which
        # under `set -e` would exit the subshell with the test's own status
        # instead of the validation's.
        if [ -t 1 ]; then
          print_error "Terraform validation failed (exit code $rc):"
          cat "$tf_log" >&2
        else
          print_error "Terraform validation failed (exit code $rc); its output is above."
        fi
        rm -f -- "$tf_log"
        exit "$rc"
      fi
    )
    if gcloud auth application-default print-access-token >/dev/null 2>&1; then
      local np_status=0 missing_apis=""
      is_existing_cluster_network_policy_satisfied "$project_id" "$cluster_name" "$region" || np_status=$?
      if [ "$np_status" -eq 2 ]; then
        print_warning "Dry-run: skipping terraform plan because existing cluster '$cluster_name' could not be queried."
      elif [ "$np_status" -ne 0 ] && { ! is_truthy "${PARAM_ACCEPT_NO_NETWORK_POLICY:-${ACCEPT_NO_NETWORK_POLICY:-false}}" || is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-false}}"; }; then
        if is_truthy "${PARAM_ENABLE_NETWORK_POLICY:-${ENABLE_NETWORK_POLICY:-false}}"; then
          print_info "Dry-run: skipping terraform plan because Calico has not yet been applied to the live cluster (a real run enables Calico prior to apply)."
        else
          print_warning "Dry-run: skipping terraform plan because existing cluster '$cluster_name' enforces no NetworkPolicy (postcondition would fail)."
          if is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-false}}"; then
            print_info "A real run will abort unless NetworkPolicy enforcement is enabled: --enable-network-policy (ENABLE_NETWORK_POLICY=true) enables the legacy Calico addon, a control-plane update that may recreate nodes (--accept-no-network-policy / ACCEPT_NO_NETWORK_POLICY=true cannot be combined with --enable-web-console)."
          else
            print_info "A real run will abort unless told which way to go: --enable-network-policy (ENABLE_NETWORK_POLICY=true) enables the legacy Calico addon, a control-plane update that may recreate nodes; --accept-no-network-policy (ACCEPT_NO_NETWORK_POLICY=true) installs without enforcement and leaves the cluster as it is."
          fi
          print_info "To enable enforcement by hand beforehand, run these two commands in this order:"
          print_info "  gcloud container clusters update $cluster_name --location $region --project $project_id --update-addons=NetworkPolicy=ENABLED"
          print_info "  gcloud container clusters update $cluster_name --location $region --project $project_id --enable-network-policy"
        fi
      elif ! is_existing_cluster_node_pools_satisfied "$project_id" "$cluster_name" "$region"; then
        if is_truthy "${PARAM_MIGRATE_NODE_POOLS:-${MIGRATE_NODE_POOLS:-false}}"; then
          print_info "Dry-run: skipping terraform plan because node pool migration to GKE_METADATA has not yet been applied to the live cluster (a real run migrates pools prior to apply)."
        else
          print_warning "Dry-run: skipping terraform plan because existing cluster '$cluster_name' has node pool(s) on legacy metadata server."
          print_info "A real run will abort unless authorized with --migrate-node-pools or MIGRATE_NODE_POOLS=true."
          print_info "To remediate manually beforehand, update each legacy node pool:"
          print_info "  gcloud container node-pools update <pool-name> --cluster $cluster_name --location $region --project $project_id --workload-metadata=GKE_METADATA"
        fi
      elif [ -n "$(scope_selector_apis)" ] \
        && missing_apis="$(scope_selector_apis_missing "$project_id")" && [ -n "$missing_apis" ]; then
        # The plan resolves a declared Shared VPC host or Metrics Scope, and
        # lists a folder's or organisation's members for an armed pool, by
        # reading APIs a real run enables prior to apply; a dry run enables
        # nothing, so its plan would be refused for a reason the real run
        # does not have. A listing that failed runs the plan and lets it speak.
        print_warning "Dry-run: skipping terraform plan because ${missing_apis// /, } is not enabled in project '$project_id', and the plan $(scope_selector_apis_reason) through it (a real run enables it prior to apply)."
        print_info "To preview anyway, enable it first: gcloud services enable ${missing_apis} --project=${project_id}"
      else
        # Reached with an unenforcing cluster only under --accept-no-network-policy,
        # whose tfvars carry the variable that passes the module's postcondition.
        if [ "$np_status" -ne 0 ]; then
          print_no_network_policy_consequences "$cluster_name"
        fi
        print_info "Previewing the resources a real run would create (terraform plan)..."
        (
          cd "$(tf_compose_dir "$repo_dir")"
          # lifecycle.sh's filter keeps helm_release's values (chart credentials
          # included) out of the plan and its diagnostics, on stdout and stderr,
          # as on every other plan; sourced for its functions alone.
          # shellcheck source=/dev/null
          KUBE_AGENTS_SOURCE_ONLY=true source ./lifecycle.sh
          run_redacted terraform plan -input=false -lock=false
        )
      fi
    else
      print_warning "No Application Default Credentials; skipping the resource preview (terraform plan)."
      print_info "Run 'gcloud auth application-default login' for a full dry-run preview."
    fi
    print_success "Dry-run execution complete! Configuration generated without touching cloud resources."
    write_json_report "DRY_RUN_SUCCESS"
    print_gateway_home_channel_unset_summary flags
    exit 0
  fi

  # Refuse before the confirmation checkpoint and before any cluster mutations
  # if adopting an existing cluster lacking required node pool migration or NetworkPolicy
  # without explicit opt-in.
  #
  # Generate-only is held to the same bar, for two reasons. The tfvars that mode
  # exists to produce cannot apply against a cluster enforcing no NetworkPolicy --
  # the gke-cluster module's postcondition refuses them -- so emitting a handoff
  # that calls those inputs validated hands the operator a plan already known to
  # fail. And the refusals name the opt-in flags (--enable-network-policy,
  # --migrate-node-pools) that the apply needs regardless, so an operator who
  # wants tfvars for such a cluster gets them by passing what they were going to
  # have to pass anyway. Running here also keeps --generate-only and the
  # interactive `g` the same choice, which install-kube-agents/SKILL.md says
  # they are: this sits above the (Y/n/g) prompt, so both routes cross it.
  check_existing_cluster_node_pools_preflight "$project_id" "$cluster_name" "$region"
  check_existing_cluster_network_policy_preflight "$project_id" "$cluster_name" "$region"
  note_stale_network_policy_acceptance "$INSTALL_ENV_FILE"

  if [ "$PARAM_GENERATE_ONLY" != "true" ] && [ "$PARAM_NON_INTERACTIVE" != "true" ]; then
    local confirm_choice=""
    prompt_read "\nProceed with automated GKE cluster & Platform Agent provisioning? (Y/n/g)" confirm_choice "y"
    case "$confirm_choice" in
      [Yy])
        # The apply is chosen: the container preflight refuses here, before
        # step 12 writes anything, as it does above the summary for -y.
        check_scope_container_access || exit 1
        check_scope_export_sink_access || exit 1
        ;;
      [Gg])
        # The handoff is chosen: the same checks only warn, as for the flag.
        PARAM_GENERATE_ONLY="true"
        check_scope_container_access "$SCOPE_CHECK_MODE_WARN"
        check_scope_export_sink_access "$SCOPE_CHECK_MODE_WARN"
        ;;
      *)
        # Not a hand-off like `g`: `n` is also a decline, so nothing is
        # recorded, and the operator is told which lines a hand-run apply
        # needs in install.env.
        warn_install_env_keys_not_recorded
        print_warning "Provisioning paused by user. Install configuration: $INSTALL_ENV_FILE"
        local paused_sizing_prefix=""
        if [ -n "${TF_VAR_sizing_profile:-}" ]; then
          paused_sizing_prefix="TF_VAR_sizing_profile=$(printf '%q' "$TF_VAR_sizing_profile") "
        fi
        print_info "To launch provisioning later, run: ${C_BOLD}cd terraform/examples/full-install && KUBE_AGENTS_STATE_BUCKET=${DEFAULT_KUBE_AGENTS_STATE_BUCKET} ${paused_sizing_prefix}./lifecycle.sh apply${C_RESET}"
        # After the lines above: the printers read the chat toggles from
        # install.env, which this route leaves as it found it.
        if is_truthy "${GOOGLE_CHAT_ENABLED:-}" || is_truthy "${SLACK_ENABLED:-}"; then
          print_info "After the apply, set up the chat app with the checklist these print:"
          print_chat_checklist_commands
        fi
        write_json_report "PAUSED"
        print_gateway_home_channel_unset_summary flags
        exit 0
        ;;
    esac
  fi

  if [ "$PARAM_GENERATE_ONLY" = "true" ]; then
    print_info "Generate-only: configuration files written. Running pre-apply validation checks..."
    check_github_org_is_organization "${GITOPS_ORG:-}" "${GITOPS_HOST:-}" "$(gitops_ca_file_for_check)"
    # Past every gate that can stop this route: a chat flag whose
    # key the install.env lacks is recorded for the handoff, and so are the
    # GitHub GitOps keys, which the handoff's lifecycle.sh apply renders.
    record_github_gitops_keys "$INSTALL_ENV_FILE"
    record_flags_into_install_env
    print_generate_only_handoff "$repo_dir" "$project_id" "$cluster_name" "$region" "$tfvars_file"
    write_json_report "GENERATE_ONLY_SUCCESS"
    print_gateway_home_channel_unset_summary flags
    exit 0
  fi

  # 12. Execute the Terraform Engine
  print_step "12. Applying the Install (Terraform + Helm)"
  print_info "Provisioning GCP APIs, GKE Cluster, cert-manager, Operator, LiteLLM gateway, and Platform Agent..."

  # Re-validate the GitOps org before spending an apply on it. The interview
  # already settled it interactively; this catches an install.env edited by hand
  # and the non-interactive flag path. Warns-only when GitHub is unreachable;
  # SKIP_GITHUB_ORG_CHECK=true bypasses it.
  check_github_org_is_organization "${GITOPS_ORG:-}" "${GITOPS_HOST:-}" "$(gitops_ca_file_for_check)"
  # A declared Shared VPC host or Metrics Scope is resolved in the plan, which
  # reads APIs the apply below is what enables; on a first install they
  # have to be on before the plan, or it is refused with the API disabled.
  enable_scope_selector_apis "$project_id"

  # The three script behaviours a data source cannot express: CMEK, the
  # Workload Identity pool, and NetworkPolicy enforcement on a cluster that
  # already exists. Only run when adopting an existing cluster; a cluster
  # created by this install already has them configured via Terraform.
  # NetworkPolicy is verified and applied first so that a refusal or failure
  # halts before permanent control-plane modifications (Workload Identity, CMEK).
  if [ "${TFVARS_CREATE_CLUSTER:-true}" = "false" ]; then
    ensure_existing_cluster_network_policy "$project_id" "$cluster_name" "$region"
    # Calico just went on under --enable-network-policy: a recorded acceptance
    # is stale from here.
    note_stale_network_policy_acceptance "$INSTALL_ENV_FILE"
    ensure_existing_cluster_workload_identity "$project_id" "$cluster_name" "$region"
    ensure_existing_cluster_cmek "$project_id" "$cluster_name" "$region"
  fi

  # The App key import sits here — after the dry-run exit and the operator's
  # confirmation (it enables the KMS API, creates permanent key rings, and
  # uploads the key, none of which a preview or a declined run may do), and
  # before the apply, whose helm release waits on a minter that can only
  # pass readiness once the key is imported. The generator enabled the
  # minter on the promise of this import, so a failed one stops the run
  # here rather than wedging the apply.
  import_github_pem "$project_id" "$region" "$cluster_name" || exit 1
  local minter_enabled_version=""
  minter_enabled_version="$(kms_key_enabled_version "${KMS_KEY:-$DEFAULT_KMS_KEY}" \
    "${KMS_KEYRING:-$DEFAULT_KMS_KEYRING}" "$(derive_kms_location "$region")" "$project_id")"
  if grep -q '^enable_github_minter = true$' "$tfvars_file" 2>/dev/null && [ -z "$minter_enabled_version" ]; then
    print_error "The GitHub minter is enabled in the generated configuration, but its KMS signing key still has no ENABLED version — the apply would wait on a minter that can never become ready."
    print_minter_restore_advice "${KMS_KEY:-$DEFAULT_KMS_KEY}" "${KMS_KEYRING:-$DEFAULT_KMS_KEYRING}" \
      "$(derive_kms_location "$region")" "$project_id" ||
      print_info "Fix the App key import (see the messages above) and re-run, or unset GITHUB_APP_ID to install without the minter."
    exit 1
  fi

  # A retry after an apply that died inside the kube-agents release: Helm
  # refuses to create a release whose name a failed one still holds, and
  # Terraform, which never recorded it, plans a create. Whenever the cluster
  # is already there -- adopted, or created by this state on the attempt that
  # died -- and only for a release no revision of which ever served. The
  # context is the one fetched before the step-11 summary for the scope check
  # (with the DNS-endpoint flag step 13 passes, since without it the fetch
  # fails on a DNS-endpoint-only cluster and the context gate below does not
  # match); the check itself refuses to look at any other context.
  if [ "${TFVARS_CLUSTER_EXISTS:-false}" = "true" ]; then
    clear_failed_initial_helm_release "$KUBE_AGENTS_HELM_RELEASE" "${NAMESPACE:-$DEFAULT_NAMESPACE}" || exit 1
    # A re-run is how INSTALL.md says to change configuration, and Helm never
    # upgrades CRDs, so the schema is applied here as upgrade.sh applies it
    # before its own apply; a field the served CRD lacked would otherwise be
    # pruned from the CR, and stay pruned.
    apply_crd_upgrades "$repo_dir"
  fi

  local provisioning_log
  provisioning_log="/tmp/kube-agents-provision-$(date -u +%Y%m%dT%H%M%SZ).log"
  print_info "Provisioning output is also being saved to: ${C_BOLD}${provisioning_log}${C_RESET}"
  # Past every gate that can stop this route (set -e makes each step above
  # one): a chat flag whose key the install.env lacks is recorded for the
  # apply.
  # The forge keys likewise, and only here: a forge switch the operator
  # previewed (--generate-only) or declined must leave install.env as it was,
  # or the next upgrade.sh would render the forge nobody applied.
  record_gitops_forge_keys "$INSTALL_ENV_FILE"
  record_github_gitops_keys "$INSTALL_ENV_FILE"
  record_flags_into_install_env
  run_lifecycle_apply "$repo_dir" "$provisioning_log"

  # The one post-apply step Terraform cannot carry: the managed-OTel scope
  # (no provider field; the GitHub App key import runs BEFORE the apply,
  # since the minter's readiness depends on it and the apply waits on the
  # minter). The OTel scope is set only on a cluster this install created —
  # silently changing the telemetry scope of a cluster somebody else made is
  # not an install's call.
  local otel_scope_set=false
  if [ "${TFVARS_CREATE_CLUSTER:-true}" = "true" ]; then
    if apply_managed_otel_scope "$project_id" "$cluster_name" "$region"; then
      otel_scope_set=true
    fi
  else
    print_info "Existing cluster: leaving its managed-OTel scope untouched. Set it yourself if you want managed OTel collection: gcloud container clusters update $cluster_name --location $region --managed-otel-scope=COLLECTION_AND_INSTRUMENTATION_COMPONENTS"
  fi

  # 12. Workload & Pod Health Verification Checkpoint
  print_step "13. Verifying Workload & Pod Health"
  local namespace="${NAMESPACE:-$DEFAULT_NAMESPACE}"
  print_info "Verifying deployment rollouts in namespace '${namespace}'..."
  GKE_DNS_ENDPOINT_FLAG=""
  gke_dns_endpoint_flag "$cluster_name" "$region" "$project_id" || true
  # shellcheck disable=SC2086
  gcloud container clusters get-credentials "$cluster_name" --location "$region" \
    --project "$project_id" $GKE_DNS_ENDPOINT_FLAG >/dev/null
  # On failure the check below names the context kubectl would have used.
  isolate_kubeconfig || true
  local expected_ctx
  expected_ctx="$(gke_context_name)"
  local current_ctx
  current_ctx="$(kubectl config current-context 2>/dev/null || true)"
  if [ "$current_ctx" != "$expected_ctx" ]; then
    print_error "kubectl current-context ('${current_ctx}') does not match expected cluster context '${expected_ctx}'."
    print_info "Failed to switch kubectl context to '${expected_ctx}'. Refusing to run health checks on the wrong cluster."
    exit 1
  fi
  if ! kubectl get ns "$namespace" --context "$expected_ctx" >/dev/null 2>&1; then
    print_error "Namespace '${namespace}' was not created. Installation is incomplete."
    exit 1
  fi
  if gitops_forge_uses_token "${GITOPS_FORGE:-github}"; then
    # The CA first: an empty token source stops the run here, and the CA
    # Secret must exist by then.
    create_gitops_ca_secret "$namespace" "$expected_ctx" || exit 1
    create_gitlab_token_secret "$namespace" "$expected_ctx" || exit 1
    create_gitlab_read_token_secret "$namespace" "$expected_ctx" || exit 1
    # Only now does the Secret hold nothing of a forge this run switched from.
    clear_gitops_pending_switch "$INSTALL_ENV_FILE"
  elif [ -n "${GITOPS_HOST:-}" ]; then
    # A GitHub Enterprise Server: the CA before the minter restart, which is
    # how the minter reads it. The broker reads it on each call.
    create_gitops_ca_secret "$namespace" "$expected_ctx" || exit 1
    restart_github_minter_for_ca "$namespace" "$expected_ctx"
  fi
  # Before the rollout checks, which are what wait out the agent restart this
  # causes.
  if [ "$otel_scope_set" = "true" ]; then
    settle_managed_otel_discovery "$namespace" "$expected_ctx"
  fi
  local slow_rollouts=()
  for deployment in "$KUBE_AGENTS_OPERATOR_DEPLOYMENT" "$LITELLM_DEPLOYMENT" "$PLATFORM_AGENT_DEPLOYMENT"; do
    if ! wait_for_deployment_object "$deployment" "$namespace" "$DEPLOYMENT_APPEAR_TIMEOUT_SECS" "$expected_ctx"; then
      print_error "Expected deployment '$deployment' was not created within ${DEPLOYMENT_APPEAR_TIMEOUT_SECS}s."
      # platform-agent-gateway is the agent, and the sandbox is the one thing
      # that stops the operator writing it while leaving everything else
      # healthy: no gvisor RuntimeClass, no Deployment, and the reason is on the
      # CR rather than in any of the logs an operator would reach for first.
      if [ "$deployment" = "$PLATFORM_AGENT_DEPLOYMENT" ] && [ "$enable_gvisor" = "true" ]; then
        print_info "The agent asks for the ${C_BOLD}gvisor${C_RESET} RuntimeClass; the operator will not create its Deployment until that RuntimeClass exists."
        print_info "Read the reason with: ${C_BOLD}kubectl get platformagent -n ${namespace} --context ${expected_ctx} -o jsonpath='{.items[*].status.conditions}'${C_RESET}"
        print_info "Re-run with ${C_BOLD}--enable-gvisor=false${C_RESET} to run the agent on the standard container runtime instead."
      fi
      exit 1
    fi
    # The agent pulls a large image and waits on LiteLLM before it reports ready,
    # so a couple of minutes is normal. Running past the budget means "still
    # coming up", not "broken": say so and keep the summary below, which carries
    # the chat links and port-forward command.
    if ! wait_for_rollout "$deployment" "$namespace" "$ROLLOUT_TIMEOUT_SECS" "$expected_ctx"; then
      slow_rollouts+=("$deployment")
      print_warning "$deployment did not report ready (after ${ROLLOUT_ELAPSED_SECS}s)."
    fi
  done
  if [ "${#slow_rollouts[@]}" -eq 0 ]; then
    print_success "All core control plane deployments are healthy and available!"
    write_json_report "SUCCESS"
  else
    print_warning "Still waiting on: ${slow_rollouts[*]}"
    print_info "Keep watching with: ${C_BOLD}kubectl rollout status deployment/${slow_rollouts[0]} -n ${namespace}${C_RESET}"
    print_info "Inspect a stuck pod with: ${C_BOLD}kubectl describe pod -l app=${slow_rollouts[0]} -n ${namespace}${C_RESET}"
    write_json_report "SUCCESS_PENDING_ROLLOUT"
  fi

  # 13. Installation Summary & Next Steps
  print_step "🎉 Installation Complete!"
  echo -e "${C_GREEN}${C_BOLD}"
  echo '============================================================================='
  echo '🏆  Kubernetes Agentic Harness (kube-agents) is Live & Operational!'
  echo '============================================================================='
  echo -e "${C_RESET}"

  echo -e "${C_BOLD}Component Status Summary:${C_RESET}"
  echo -e "  • ${C_CYAN}GCP Project:${C_RESET} ${project_id} (Project Number: ${project_number})"
  echo -e "  • ${C_CYAN}GKE Cluster:${C_RESET} ${cluster_name} (${region}, GKE $(cluster_mode_label "${TFVARS_CLUSTER_MODE:-$cluster_mode}"))"
  echo -e "  • ${C_CYAN}Runtime Isolation:${C_RESET} ${enable_gvisor:-false} (gVisor Sandbox)"
  echo -e "  • ${C_CYAN}Model Provider:${C_RESET} ${model_provider} (${model_default_name})"
  echo -e "  • ${C_CYAN}Permission Mode:${C_RESET} ${permission_set}"
  chat_summary_project="${chat_project_id:-$project_id}"
  chat_summary_project_number="$project_number"
  if [ "${google_chat_enabled:-false}" = "true" ]; then
    if [ -n "${chat_project_id:-}" ] && [ "$chat_project_id" != "$project_id" ]; then
      chat_summary_project_number="$(gcloud projects describe "$chat_project_id" --format="value(projectNumber)" 2>/dev/null || echo "")"
    fi
    if [ -n "$chat_summary_project_number" ]; then
      echo -e "  • ${C_CYAN}Google Chat Direct Bot Link:${C_RESET} ${C_UNDERLINE}https://chat.google.com/dm/${chat_summary_project_number}${C_RESET}"
    fi
    echo -e "  • ${C_CYAN}Google Chat App Console:${C_RESET} ${C_UNDERLINE}https://console.cloud.google.com/apis/api/chat.googleapis.com/hangouts-chat?project=${chat_summary_project}${C_RESET}"
  fi
  if [ "${slack_enabled:-false}" = "true" ]; then
    echo -e "  • ${C_CYAN}Slack App Link:${C_RESET} ${C_UNDERLINE}https://app.slack.com/client${C_RESET}"
  fi
  if [ "$PARAM_ENABLE_WEBUI" = "true" ]; then
    echo -e "  • ${C_CYAN}Hermes Web UI (Port 9119):${C_RESET} ${C_GREEN}Enabled${C_RESET}"
    # A sandboxed pod cannot be reached with `kubectl port-forward`: the forward
    # is established in the host-side CNI netns while the dashboard listens in
    # the sandbox's own network stack, so the connection is refused. The relay
    # in scripts/exec_tunnel.py goes through `kubectl exec` instead; print
    # whichever one will actually work here.
    if [ "${enable_gvisor:-false}" = "true" ]; then
      echo -e "    ${C_YELLOW}Workstation Access Command:${C_RESET} ${repo_dir}/scripts/hermes-dashboard-tunnel.py"
      echo -e "      (the agent is sandboxed under gVisor, which kubectl port-forward cannot reach)"
    else
      echo -e "    ${C_YELLOW}Workstation Access Command:${C_RESET} kubectl port-forward deploy/${PLATFORM_AGENT_DEPLOYMENT} -n ${namespace} 9119:9119"
    fi
    echo -e "    ${C_YELLOW}Browser Dashboard URL:${C_RESET} ${C_UNDERLINE}http://localhost:9119${C_RESET}"
  fi
  if is_truthy "${PARAM_ENABLE_WEB_CONSOLE:-${WEB_CONSOLE_ENABLED:-$DEFAULT_ENABLE_WEB_CONSOLE}}"; then
    print_web_console_access "$namespace"
  fi
  print_event_watcher_summary "$(live_event_watcher_state "$namespace" "$expected_ctx")"
  if is_truthy "${PARAM_ENABLE_STOCKOUT_INVESTIGATOR:-$DEFAULT_ENABLE_STOCKOUT_INVESTIGATOR}"; then
    echo -e "  • ${C_CYAN}GKE Stockout Investigator:${C_RESET} ${C_GREEN}Enabled${C_RESET} (monitoring cluster-autoscaler noScaleUp events)"
  else
    echo -e "  • ${C_CYAN}GKE Stockout Investigator:${C_RESET} Disabled (enable with ${C_BOLD}--enable-stockout-investigator${C_RESET}, ENABLE_STOCKOUT_INVESTIGATOR=true in install.env, or ./install.sh --menu)"
  fi

  export CHAT_PROJECT_NUMBER="$chat_summary_project_number"
  print_chat_setup_checklists
  # Repeated here, where the checklists above give their instructions. Arm 4
  # prints it as well, for the runs that never reach the end of main().
  if [ "$chat_choice" = "4" ]; then
    echo ""
    _prompt_no_chat_enabled true
  fi
  print_gateway_home_channel_unset_summary flags
}

if [ "${KUBE_AGENTS_SOURCE_ONLY:-false}" != "true" ]; then
  main "$@"
else
  echo "ℹ️ Sourced install.sh functions without executing main (KUBE_AGENTS_SOURCE_ONLY=true)." >&2
fi
