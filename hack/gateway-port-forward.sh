#!/usr/bin/env bash
# ==============================================================================
# Port-forward a gateway door to the replica that serves it
# ==============================================================================
# The A2A gateway's inject and A2A doors bind the pod's loopback, so a
# port-forward is the only way in. With more than one gateway replica only the
# holder of the gateway's Lease serves them, and a standby answers every request
# with 503 (docs/designs/gateway-replicas.md, "Reaching the active replica over
# HTTP"). This forwards to the holder's pod, reads the Lease every few seconds
# while it runs, and restarts the port-forward on the new holder when the lease
# moves or the port-forward drops. With no Lease, an unelected gateway, it
# forwards the door's Service as before. The holder is used only if it is one
# of the pods the door's Service selects: the door's token travels over the
# tunnel, and a Lease's holder is a string anyone who can write the Lease sets.
#
# Usage: hack/gateway-port-forward.sh [door-port] [local-port]
#   door-port   the door's port in the pod (default 8099, the inject door)
#   local-port  the local side (default: the door's port)
#
# Environment:
#   NAMESPACE              the install's namespace (default kubeagents-system)
#   CR_NAME                the PlatformAgent's name (default platform-agent)
#   KUBE_CONTEXT           a kubectl context to pin (default: the current one)
#   DOOR_SERVICE           the door's Service (default <CR_NAME>-a2a-inject);
#                          set it for the A2A door, whose Service has another
#                          name
#   HOLDER_POLL_SECONDS    seconds between Lease reads while a forward runs
#                          (default 5; positive decimal such as 0.05)
#   RESPAWN_DELAY_SECONDS  seconds between a dropped forward and the next
#                          (default 2; positive decimal such as 0.05)
#
# Ctrl-C stops it.
set -euo pipefail

readonly DEFAULT_NAMESPACE="kubeagents-system"
readonly DEFAULT_CR_NAME="platform-agent"
readonly DEFAULT_DOOR_PORT="8099"
readonly LEASE_SUFFIX="-a2a-gateway"
readonly DOOR_SERVICE_SUFFIX="-a2a-inject"
# A pause between a dropped port-forward and the next, about the election's
# retry period: a released lease is taken within it.
readonly DEFAULT_RESPAWN_DELAY_SECONDS=2
# How often the Lease is read while a port-forward runs. A handover where the
# old leader's pod survives (its container restarts as a standby) leaves the
# port-forward up, so only a read notices.
readonly DEFAULT_HOLDER_POLL_SECONDS=5
# Positive ASCII decimal number (integer or fractional with digits on both
# sides of the point, at least one non-zero digit). Both GNU and BSD sleep
# accept this form, explicit digit lists avoid locale-collated ranges under
# UTF-8 locales, and anchoring rejects flags, suffixes, and whitespace.
readonly POSITIVE_DECIMAL_PATTERN='^[0123456789]+(\.[0123456789]+)?$'
readonly NONZERO_DIGIT_PATTERN='[123456789]'
# A Service's selector as a label selector, with a trailing comma to trim.
# shellcheck disable=SC2016 # a go-template, not a shell expansion
readonly SELECTOR_TEMPLATE='{{range $k, $v := .spec.selector}}{{$k}}={{$v}},{{end}}'

readonly NAMESPACE="${NAMESPACE:-${DEFAULT_NAMESPACE}}"
readonly CR_NAME="${CR_NAME:-${DEFAULT_CR_NAME}}"
readonly DOOR_PORT="${1:-${DEFAULT_DOOR_PORT}}"
readonly LOCAL_PORT="${2:-${DOOR_PORT}}"
readonly LEASE="${CR_NAME}${LEASE_SUFFIX}"
readonly DOOR_SERVICE="${DOOR_SERVICE:-${CR_NAME}${DOOR_SERVICE_SUFFIX}}"
readonly RESPAWN_DELAY_SECONDS="${RESPAWN_DELAY_SECONDS:-${DEFAULT_RESPAWN_DELAY_SECONDS}}"
readonly HOLDER_POLL_SECONDS="${HOLDER_POLL_SECONDS:-${DEFAULT_HOLDER_POLL_SECONDS}}"

require_positive_decimal() {
  local name="$1" value="$2"
  if [[ ! "${value}" =~ ${POSITIVE_DECIMAL_PATTERN} ]] || [[ ! "${value}" =~ ${NONZERO_DIGIT_PATTERN} ]]; then
    echo "${name} must be a positive number of seconds, got: ${value}" >&2
    exit 1
  fi
}

require_positive_decimal "HOLDER_POLL_SECONDS" "${HOLDER_POLL_SECONDS}"
require_positive_decimal "RESPAWN_DELAY_SECONDS" "${RESPAWN_DELAY_SECONDS}"

k() {
  if [ -n "${KUBE_CONTEXT:-}" ]; then
    kubectl --context "${KUBE_CONTEXT}" -n "${NAMESPACE}" "$@"
  else
    kubectl -n "${NAMESPACE}" "$@"
  fi
}

# The Lease's holder: "" when there's no Lease or nobody holds it. Fails,
# saying why on stderr, when the read itself fails (a timeout, a Forbidden),
# so the caller can tell that from a lease nobody holds.
read_holder() {
  local out err rc=0
  err="$(mktemp)"
  out="$(k get lease "${LEASE}" -o jsonpath='{.spec.holderIdentity}' 2>"${err}")" || rc=$?
  if [ "${rc}" -ne 0 ] && ! grep -q NotFound "${err}"; then
    echo "reading lease ${LEASE} failed: $(tr '\n' ' ' <"${err}")" >&2
    rm -f "${err}"
    return 1
  fi
  rm -f "${err}"
  [ "${rc}" -eq 0 ] && printf '%s' "${out}"
  return 0
}

# The target for a holder: its pod, if the door's Service selects it, or the
# Service. Says why on stderr when it falls back, unless the second argument
# is "quiet": a poll re-checking a holder it already warned about.
target_for() {
  local holder="$1" quiet="${2:-}" selector pods err
  if [ -z "${holder}" ]; then
    echo "svc/${DOOR_SERVICE}"
    return 0
  fi
  say() { [ "${quiet}" = "quiet" ] || echo "$*" >&2; }
  # A pod's name and nothing else: the holder is a free string, and one with
  # a newline would pass grep -F below as two patterns.
  case "${holder}" in
    *[!a-z0-9.-]*)
      say "lease ${LEASE} names a holder that isn't a pod name; using svc/${DOOR_SERVICE}"
      echo "svc/${DOOR_SERVICE}"
      return 0
      ;;
  esac
  err="$(mktemp)"
  if ! selector="$(k get svc "${DOOR_SERVICE}" -o "go-template=${SELECTOR_TEMPLATE}" 2>"${err}")"; then
    say "reading svc/${DOOR_SERVICE}'s selector failed; using the service: $(tr '\n' ' ' <"${err}")"
  elif [ -z "${selector}" ]; then
    # An empty selector would list every pod in the namespace.
    say "svc/${DOOR_SERVICE} has no selector; using the service"
  elif ! pods="$(k get pods -l "${selector%,}" -o name 2>"${err}")"; then
    say "listing the pods svc/${DOOR_SERVICE} selects failed; using the service: $(tr '\n' ' ' <"${err}")"
  elif grep -qxF "pod/${holder}" <<<"${pods}"; then
    rm -f "${err}"
    echo "pod/${holder}"
    return 0
  else
    say "lease ${LEASE} names ${holder}, which is not a pod svc/${DOOR_SERVICE} selects; using the service"
  fi
  rm -f "${err}"
  echo "svc/${DOOR_SERVICE}"
}

pf_pid=""
sleep_pid=""
stopping=""
defer_exit=""

stop_children() {
  # Send SIGTERM without calling wait: in bash 5.3, calling wait on a pid from
  # inside a trap that interrupted an outer wait can block until another child
  # (pf_pid) exits, even after the target pid is already gone.
  if [ -n "${sleep_pid}" ]; then
    kill "${sleep_pid}" 2>/dev/null || true
    sleep_pid=""
  fi
  if [ -n "${pf_pid}" ]; then
    kill "${pf_pid}" 2>/dev/null || true
    pf_pid=""
  fi
}

stop_and_exit() {
  local code="${1:-0}"
  trap '' INT TERM
  stop_children
  exit "${code}"
}

# shellcheck disable=SC2329 # invoked by the INT and TERM trap
cleanup() {
  stopping=1
  # When a signal lands between launching a background child and storing its
  # pid, return without installing SIG_IGN (which a not-yet-forked child would
  # inherit across exec) so the caller stores $! and stops both children.
  if [ -z "${defer_exit}" ]; then
    stop_and_exit 0
  fi
}

interruptible_sleep() {
  # Backgrounded and waited on, not run in the foreground: bash defers a trap
  # until a foreground command returns, which held INT/TERM for the whole pause.
  defer_exit=1
  sleep "$1" &
  sleep_pid=$!
  defer_exit=""
  if [ -n "${stopping}" ]; then
    stop_and_exit 0
  fi
  local rc=0
  wait "${sleep_pid}" 2>/dev/null || rc=$?
  sleep_pid=""
  if [ -n "${stopping}" ]; then
    stop_and_exit 0
  fi
  if [ "${rc}" -ne 0 ]; then
    stop_and_exit "${rc}"
  fi
}

trap cleanup INT TERM
while true; do
  holder="$(read_holder)" || holder=""
  target="$(target_for "${holder}")"
  echo "forwarding 127.0.0.1:${LOCAL_PORT} to ${target}:${DOOR_PORT} in ${NAMESPACE}" >&2
  # kubectl itself is the background job, not the k function: $! must be
  # the process holding the port, or a kill leaves the forward running.
  pf=(kubectl)
  if [ -n "${KUBE_CONTEXT:-}" ]; then
    pf+=(--context "${KUBE_CONTEXT}")
  fi
  pf+=(-n "${NAMESPACE}" port-forward "${target}" "${LOCAL_PORT}:${DOOR_PORT}")
  defer_exit=1
  "${pf[@]}" &
  pf_pid=$!
  defer_exit=""
  if [ -n "${stopping}" ]; then
    stop_and_exit 0
  fi
  while kill -0 "${pf_pid}" 2>/dev/null; do
    interruptible_sleep "${HOLDER_POLL_SECONDS}"
    # A read that fails moves nothing: keep the forward that's up.
    now_holder="$(read_holder)" || continue
    # The Lease read alone shows a move. The Service check runs again only
    # when the holder changed, or when the last answer was the Service (a
    # holder it didn't select then may be selected now).
    if [ "${now_holder}" = "${holder}" ] && [ "${target}" = "pod/${holder}" ]; then
      continue
    fi
    # The same holder re-checked (the last answer was the Service) has
    # already been warned about.
    quiet=""
    [ "${now_holder}" = "${holder}" ] && quiet="quiet"
    holder="${now_holder}"
    now="$(target_for "${holder}" "${quiet}")"
    if [ "${now}" != "${target}" ]; then
      echo "the lease moved to ${now}; restarting the port-forward" >&2
      kill "${pf_pid}" 2>/dev/null || true
      break
    fi
  done
  wait "${pf_pid}" 2>/dev/null || true
  pf_pid=""
  interruptible_sleep "${RESPAWN_DELAY_SECONDS}"
done
