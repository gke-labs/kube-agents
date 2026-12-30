#!/usr/bin/env bash
# Entrypoint for the credential-proxy container.
#
# Several peer services live here, not one service with helpers. They share a
# container because they all need credentials, and credentials are deliberately
# kept out of the agent sandbox — not because any of them belongs to another:
#
#   credential_proxy.py   executes credentialed CLIs on behalf of the sandbox
#   envoy                 fronts the credential proxy on loopback
#   k8s-event-watcher     watches cluster API servers and reports events
#   drift-detector        reads GKE admin-activity audit records from Pub/Sub
#                         and reports the ones a person made outside git
#   audit_report_store.py the broker-only audit-report store listener, in the
#                         api-proxy role only (start_audit_report_store)
#   findings_listener.py  the broker-only door to the findings routes, the
#                         events read and the record insert of Session KV,
#                         in the api-proxy role only, and only with its
#                         switch set (start_findings_listener)
#
# CREDENTIAL_PROXY_ROLE selects which of them start, because they no longer all
# run in the same pod. It is the same variable and the same four values
# credential_proxy.py's resolve_role() reads; this script decides which
# processes to launch and that function decides which halves of the runtime to
# serve. `broker` is the credential pod: Envoy and the credential runtime, which
# the sandbox reaches over a Service. `api-proxy` is what is left in the gateway
# pod — the watcher and the drift detector, which both post to the Session KV
# server on that pod's loopback, and the API authenticator, which forwards to
# the Hermes gateway on the same loopback. None of those is a credential path
# the agent container can drive, which is the point of the split. `combined` is
# the sidecar arrangement and stays the default so an image paired with an older
# operator behaves as it did. `exec` is the exec tier's pod
# (docs/designs/credential-broker-exec-tier.md): Envoy and the credential
# runtime, as in `broker`, and no watcher or detector.
#
# They differ in how their failure is treated. Envoy and the credential runtime
# are the container's reason to exist: if either dies the agent loses every
# credentialed command, so their exit ends the container and Kubernetes
# restarts it. The watcher and the drift detector are best-effort observability
# — losing either must not take the credential path down with it, so each is
# supervised and restarted in place instead. They are also the two that can be
# switched off deliberately, in opposite directions: EVENT_WATCHER_ENABLED=false
# skips the watcher, which is the emergency stop for an event storm, while the
# detector starts only when DRIFT_DETECTOR_ENABLED says so, because the Pub/Sub
# subscription it reads exists only where an install asked for it. See
# event_watcher_disabled and drift_detector_enabled below.
set -euo pipefail

# The sandbox runs as a different user (see the UID constants in the operator's
# platformagent_manifests.go) and shares only the agent PVC with this container.
# Proxied commands run here but write there — a clone, a commit, a kubeconfig pin
# in a profile home — and the sandbox has to be able to change what they leave
# behind. The shared fsGroup gives it the group; this gives the group write.
# Credential state lives on this container's own emptyDir volumes, which nothing
# else mounts, so the wider mode does not widen who can read a credential.
umask 0002

# An exit status over this is a signal: status - SIGNAL_EXIT_BASE.
# report_credential_path_exit reads it. Below the umask, like everything.
readonly SIGNAL_EXIT_BASE=128

# Below the umask, and nothing goes above it: `tests/test_startup_umask.py`
# asserts the umask is the first line here that could create a file, because one
# sitting under a `mkdir` reads as the control while doing none of its job.
#
# Exported, not just assigned: the runtime reads the same variable, and an
# unset one would otherwise reach it as its own default rather than as the one
# defaulted here. Two defaults that have to agree is a way for them not to.
export CREDENTIAL_PROXY_ROLE="${CREDENTIAL_PROXY_ROLE:-combined}"
case "${CREDENTIAL_PROXY_ROLE}" in
  combined | broker | api-proxy | exec) ;;
  *)
    echo "start-services: unknown CREDENTIAL_PROXY_ROLE=${CREDENTIAL_PROXY_ROLE}" >&2
    exit 1
    ;;
esac

# Watcher restart policy. The watcher is retried in place rather than being
# allowed to end the container, so these bound how hard a permanently broken
# one is retried and how long it must survive to count as recovered.
WATCHER_RETRY_MIN_SECONDS="${WATCHER_RETRY_MIN_SECONDS:-10}"
WATCHER_RETRY_MAX_SECONDS="${WATCHER_RETRY_MAX_SECONDS:-120}"
WATCHER_HEALTHY_RUN_SECONDS="${WATCHER_HEALTHY_RUN_SECONDS:-120}"

# Drift detector restart policy, the same shape and the same reasoning as the
# watcher's above: retried in place, best-effort, never allowed to end the
# container. The values match deliberately — both processes fail for the same
# kinds of reason (a credential that is not there yet, an API that is briefly
# unreachable), and two different backoff curves in one container would be a
# thing to explain rather than a thing to tune.
DRIFT_RETRY_MIN_SECONDS="${DRIFT_RETRY_MIN_SECONDS:-10}"
DRIFT_RETRY_MAX_SECONDS="${DRIFT_RETRY_MAX_SECONDS:-120}"
DRIFT_HEALTHY_RUN_SECONDS="${DRIFT_HEALTHY_RUN_SECONDS:-120}"

# Consecutive failed starts (short exits, or a no-pull exit of any length; see
# DRIFT_EXIT_NO_PULL) before the detector's failure is stated as a
# consequence rather than logged as an exit. Three, as for the watcher: one is
# ordinary during startup, and by the third the cause is not transient.
DRIFT_SHORT_EXIT_ALERT_COUNT="${DRIFT_SHORT_EXIT_ALERT_COUNT:-3}"

# The detector's status for "no pull succeeded within --first-pull-deadline"
# (exitNoPull in k8s-operator/cmd/drift-detector/main.go, #1936). That exit
# comes after minutes of running, so the run-time rule above would read it as
# healthy and the ALERT could never fire for a subscription that does not exist
# or a missing roles/pubsub.subscriber grant. It counts as a failed start
# however long the run was. Fixed, not read from the environment: it has to
# match the binary.
readonly DRIFT_EXIT_NO_PULL=69

# The audit-report store listener's restart policy (start_audit_report_store),
# retried in place like the watcher. Fixed, not read from the environment:
# spec.deployment.env reaches this container unfiltered.
readonly AUDIT_REPORT_STORE_RETRY_MIN_SECONDS=5
readonly AUDIT_REPORT_STORE_RETRY_MAX_SECONDS=300
readonly AUDIT_REPORT_STORE_HEALTHY_RUN_SECONDS=60
# The listener itself. Run as a script, which binds port 8700
# (audit_report_store.LISTEN_PORT, auditReportStorePort in the operator) so
# that a port another process in the pod already holds is a loud ALERT naming it.
readonly AUDIT_REPORT_STORE_SCRIPT=/opt/defaults/scripts/audit_report_store.py

# The findings listener's restart policy (start_findings_listener), fixed for
# the same reason as the audit-report store's.
readonly FINDINGS_LISTENER_RETRY_MIN_SECONDS=5
readonly FINDINGS_LISTENER_RETRY_MAX_SECONDS=300
readonly FINDINGS_LISTENER_HEALTHY_RUN_SECONDS=60
# The listener, run as a script, which binds port 8701
# (findings_listener.LISTEN_PORT), and
# its start: findings_key.py derives the findings key, the events key and the
# record insert key from SESSION_KV_API_KEY and runs the listener in its own
# place, in an environment that has those three keys and does not have
# SESSION_KV_API_KEY.
readonly FINDINGS_LISTENER_SCRIPT=/opt/defaults/scripts/findings_listener.py
readonly FINDINGS_KEY_SCRIPT=/opt/defaults/scripts/findings_key.py
# What findings_key.py exits with when SESSION_KV_API_KEY is empty
# (findings_key.EXIT_NO_KEY): there is no findings key, and no later start
# would have one, so the supervisor stops.
readonly FINDINGS_KEY_EXIT_NO_KEY=78

# The session-credential revocation process's restart policy
# (start_session_revocations), fixed for the same reason. Short at the
# bottom: while it is down every session credential is refused.
readonly SESSION_REVOCATIONS_RETRY_MIN_SECONDS=1
readonly SESSION_REVOCATIONS_RETRY_MAX_SECONDS=30
readonly SESSION_REVOCATIONS_HEALTHY_RUN_SECONDS=60

# Where the watcher and the detector post. Not overridable, unlike the values
# above: it is the Session KV server on this pod's loopback, fixed by where those
# two processes run rather than by anything an operator chooses. Named rather
# than written into the two flag lists below because a literal there would be the
# one piece of this container's internal wiring that is only discoverable by
# reading a command line — and because the same address written twice is the
# second copy nobody updates.
readonly KV_DAEMON_HOST=127.0.0.1
readonly KV_DAEMON_PORT=8699
readonly KV_DAEMON_URL="http://${KV_DAEMON_HOST}:${KV_DAEMON_PORT}"

# The agent gateway the daemon starts each triage turn on, on the same loopback
# (session_kv_server.py's PLATFORM_API_URL default). The watcher waits for it to
# answer before it watches events: the daemon accepts an inject before it starts
# the turn, so an event offered while the gateway boots would rest on the
# daemon's retries, which give up after a bounded wait.
readonly AGENT_GATEWAY_URL="http://127.0.0.1:8642"

# The address every listener in the baked Envoy config binds, which start_envoy
# rebinds to the address the operator passes (0.0.0.0 in the broker Pod, so the
# Pod IP answers). Named so the rewrite and the check that it reached every
# listener read the same literal.
readonly ENVOY_LOOPBACK_ADDRESS=127.0.0.1

# How long to wait for that daemon to start listening before launching the
# detector anyway. This container is a native sidecar, so it starts before the
# platform-agent container the daemon runs in, and the detector's startup check
# against the daemon is fatal by design — it refuses to run against a daemon
# that does not advertise the drift kind, because such a daemon answers 200 to
# every record while misfiling it. Without a wait the detector therefore exits
# on connection-refused two or three times on every cold start, and the third
# short exit prints the ALERT below, which says out-of-band changes are not
# being detected when in fact nothing is wrong yet.
#
# Five minutes because the thing being waited for is the whole agent image
# coming up, not a socket bind. Overshooting costs a silent detector for as long
# as the daemon is genuinely down; undershooting costs the false ALERT this
# exists to remove, on an install where everything is working.
DRIFT_DAEMON_WAIT_SECONDS="${DRIFT_DAEMON_WAIT_SECONDS:-300}"
DRIFT_DAEMON_POLL_SECONDS="${DRIFT_DAEMON_POLL_SECONDS:-2}"

# The floor under every tunable above. All of them arrive from the environment,
# and `spec.deployment.env` reaches this container unfiltered, so a hand-written
# value is the realistic source of a bad one. Every way of getting one wrong ends
# with the same symptom -- a container that stays Ready with nothing in the log --
# which is why they are corrected here rather than acted on where they are read.
#
# Zero is the dangerous value in a backoff, because it survives every check the
# retry loops already make: `sleep 0` returns at once, `0 * 2` stays 0, and the
# cap comparison never lifts it, so a detector or watcher that exits quickly is
# re-exec'd as fast as the kernel allows, for the life of the pod, in the same
# container as the API authenticator. A zero daemon poll never advances the wait
# loop's counter, so the detector is never launched at all — silent in the worst
# way, because a process that never started has no short exits and the
# supervisor's ALERT below cannot fire either.
#
# A non-numeric value fails harder and just as quietly. `sleep abc` returns
# non-zero and errexit ends the supervisor subshell; worse, the bare-word
# comparisons these feed (`[[ "${ran}" -ge "${WATCHER_HEALTHY_RUN_SECONDS}" ]]`)
# treat the value as a variable name, so under `set -u` it is a fatal
# "abc: unbound variable" on the loop's first pass.
#
# A leading zero is the quiet one. It satisfies `^[0-9]+$`, so a check that only
# tested the shape would pass it through, and then every later `$(( ))` that
# touches it fails as a bad octal literal — `08: value too great for base` — which
# under errexit is the same dead supervisor by a third route. Normalising here is
# the fix; testing for it at each use site is the bug waiting to be reintroduced.
#
# Correct rather than reject. These are an escape hatch for a slow cluster, not a
# configuration surface anyone is expected to get right, and a container that
# refuses to start over a mistyped backoff is a worse outcome than one that backs
# off differently than intended. A substitution says so on stderr so the
# difference is discoverable; a normalisation does not, because `08` and `8` are
# the same request.
# shellcheck disable=SC2034  # read indirectly, as clamp_at_least's default floor name
readonly MIN_SETTING_VALUE=1

# The shapes the watcher's duration and count flags are allowed to take: a
# subset of what Go's flag package accepts, so that every value inside a
# pattern (and, for a duration, inside duration_nanoseconds' range check) is
# one the binary parses, and a value outside it only ever reaches the
# fallback. A duration is time.ParseDuration's grammar narrowed five ways: no
# sign (validate() rejects a negative settle, span or quiet period, and the
# filter replaces a negative hold with its default anyway); no `µs`, `.5h` or
# `1.h`; at most eighteen integer and three fraction digits per component,
# which keeps the arithmetic below inside bash's int64; at most sixteen
# components, which bounds duration_nanoseconds' loop (it rescans what is left
# on every pass, so a value of thousands of components would hold PID 1 for
# minutes before anything listens); and no more than
# WATCHER_DURATION_MAX_HOURS in all. A count is plain decimal,
# at most eighteen digits: the flag package reads ints with a base prefix, so
# `08` is a bad octal literal there and `0x10` is sixteen, and nineteen digits
# can overflow an int64, which it rejects as out of range.
readonly WATCHER_DURATION_PATTERN='^(0|([0-9]{1,18}(\.[0-9]{1,3})?(ns|us|ms|s|m|h)){1,16})$'
readonly WATCHER_COUNT_PATTERN='^[0-9]{1,18}$'

# Nanoseconds in one of each unit WATCHER_DURATION_PATTERN admits, and the
# largest duration Go represents, for the size checks: whether a duration fits
# Go's int64 of nanoseconds (`3000000h` does not), and whether it is above
# zero once Go has truncated it to whole nanoseconds (`0.5ns` is not).
readonly NS_PER_US=1000
readonly NS_PER_MS=1000000
readonly NS_PER_S=1000000000
readonly NS_PER_M=60000000000
readonly NS_PER_H=3600000000000
readonly NS_MAX=9223372036854775807
readonly DECIMAL_BASE=10

# The longest duration a tunable may be, far below Go's limit of about
# 2562047h. The watcher adds its own constants to two of them (the settle
# period plus its quiet slack, the scale-up hold plus the staleness window),
# and either sum wraps negative within minutes of Go's limit. A million hours
# is over a century, so no tunable meant as one is refused, and the headroom
# does not depend on what those constants are.
readonly WATCHER_DURATION_MAX_HOURS=1000000

# Rewrite the *named* variable, in place, to a decimal integer of at least the
# value held by $2 (default MIN_SETTING_VALUE). By name on both sides because the
# point is to correct what the rest of the script reads, and because the message
# has to name the setting that was wrong and the setting that set the floor —
# which are not the same one when a ceiling is raised to meet its minimum.
clamp_at_least() {
  local name="$1"
  local floor_name="${2:-MIN_SETTING_VALUE}"
  local floor="${!floor_name}"
  local value="${!name}"

  # Short-circuit order matters: the arithmetic on the right is only reached for
  # a value the pattern already proved is all digits.
  if [[ "${value}" =~ ^[0-9]+$ ]] && [[ "$((10#${value}))" -ge "${floor}" ]]; then
    printf -v "${name}" '%s' "$((10#${value}))"
    return 0
  fi

  printf -v "${name}" '%s' "${floor}"
  echo "start-services: ${name}=${value} is not usable (minimum ${floor_name}=${floor}); using ${floor}" >&2
}

# Rewrite the *named* variable, in place, to the literal `true` or `false` that
# Go's flag package parses. Correct rather than reject, for the reason given
# above: these values reach the watcher as `--flag=${value}`, and an unparseable
# one is a flag error, which is an immediate non-zero exit on every start — the
# supervisor's backoff loop and three ALERT lines, for a typo. An unrecognised
# value lands on the caller's default and says so.
#
# The list is a superset of the one event_watcher_disabled carries below, and
# the two are not folded together because they fail in different directions:
# that one has a fixed answer for an unrecognised value (keep watching) and a
# message naming what would otherwise go silent, while this one returns
# whatever its caller nominates.
#
# `t`/`T`/`f`/`F` are here because strconv.ParseBool, which is what the flag
# package calls, accepts them. Without those arms a value the binary would have
# read as false falls to the fallback and is rewritten to the *opposite* of
# what was asked for -- an operator who sets `F` to switch a hold off gets it
# on, with only a line on stderr. Rejecting a spelling is safe; silently
# inverting one is not, so this list must stay at least as wide as
# ParseBool's.
# Surrounding whitespace is stripped before the match for the same reason the
# table is wide. A `case` pattern matches the whole word, so `false ` -- a
# quoted YAML scalar, a wrapper's printf, a copy-paste -- misses every arm and
# lands on the fallback, which inverts it. The intent of `false ` is not in
# doubt, and a value whose intent *is* in doubt still reaches the fallback.
normalize_boolean() {
  local name="$1"
  local fallback="$2"
  local value="${!name}"
  # Leading, then trailing. Both expansions are literal-quoted so the inner
  # pattern is not re-globbed, and both are no-ops on an already-clean value.
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"

  case "${value}" in
    [Tt] | [Tt][Rr][Uu][Ee] | 1 | [Yy][Ee][Ss] | [Oo][Nn]) printf -v "${name}" '%s' true ;;
    [Ff] | [Ff][Aa][Ll][Ss][Ee] | 0 | [Nn][Oo] | [Oo][Ff][Ff]) printf -v "${name}" '%s' false ;;
    *)
      printf -v "${name}" '%s' "${fallback}"
      echo "start-services: ${name}=${value} is not a recognised boolean; using ${fallback}" >&2
      ;;
  esac
}

# Set the *named* variable to the whole nanoseconds Go's time.ParseDuration
# reads $2 as, $2 being a duration WATCHER_DURATION_PATTERN already admitted,
# and fail without setting it if Go would reject the value as out of range.
# Each component's fraction is truncated as Go truncates it, and every
# addition is checked against NS_MAX before it is made, as Go checks it. By
# name, like the normalisers, so a caller reads the answer without a subshell.
duration_nanoseconds() {
  local out="$1"
  local rest="$2"
  local total=0 whole fraction unit per part
  while [[ "${rest}" =~ ^([0-9]+)(\.([0-9]+))?(ns|us|ms|s|m|h)([0-9].*)?$ ]]; do
    whole="${BASH_REMATCH[1]}"
    fraction="${BASH_REMATCH[3]}"
    unit="${BASH_REMATCH[4]}"
    rest="${BASH_REMATCH[5]}"
    case "${unit}" in
      ns) per=1 ;;
      us) per="${NS_PER_US}" ;;
      ms) per="${NS_PER_MS}" ;;
      s) per="${NS_PER_S}" ;;
      m) per="${NS_PER_M}" ;;
      h) per="${NS_PER_H}" ;;
    esac
    # Divided before multiplied, so the test itself cannot overflow.
    if ((10#${whole} > (NS_MAX - total) / per)); then
      return 1
    fi
    total=$((total + 10#${whole} * per))
    if [[ -n "${fraction}" ]]; then
      part=$((10#${fraction} * per / DECIMAL_BASE ** ${#fraction}))
      if ((part > NS_MAX - total)); then
        return 1
      fi
      total=$((total + part))
    fi
  done
  printf -v "${out}" '%s' "${total}"
}

# Rewrite the *named* variable, in place, to a duration the watcher's flag
# parser and validate() both accept, or to $2 if it is not one. The same
# contract as normalize_boolean above, for the same reason: the value is pasted
# into `--flag=${value}`, and one the watcher rejects is an exit on every start
# -- the supervisor's backoff, `NO cluster events are being watched`, and a
# container that stays Ready -- for a missing unit. $3, when set, also refuses
# zero, for a flag whose validate() refuses zero or whose zero the watcher
# replaces with its default without a log line.
normalize_duration() {
  local name="$1"
  local fallback="$2"
  local positive="${3:-}"
  local value="${!name}"
  local nanoseconds=0
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"

  # Zero is measured in nanoseconds rather than read off the digits: `0.5ns`
  # has a non-zero digit and is still zero to the watcher.
  if [[ "${value}" =~ ${WATCHER_DURATION_PATTERN} ]] && duration_nanoseconds nanoseconds "${value}" &&
    ((nanoseconds <= WATCHER_DURATION_MAX_HOURS * NS_PER_H)) &&
    { [[ -z "${positive}" ]] || ((nanoseconds > 0)); }; then
    printf -v "${name}" '%s' "${value}"
    return 0
  fi

  printf -v "${name}" '%s' "${fallback}"
  echo "start-services: ${name}=${value} is not a usable duration (a Go duration such as 2m or 90s, up to eighteen digits and three decimals per number and sixteen numbers, at most ${WATCHER_DURATION_MAX_HOURS}h${positive:+, above zero}); using ${fallback}" >&2
}

# Rewrite the *named* variable, in place, to a decimal count the watcher's flag
# parser accepts, or to $2 if it is not one. Leading zeros are dropped rather
# than reported, as clamp_at_least drops them: `08` and `8` are the same
# request, and only the binary would have read them differently. $3, when set,
# also refuses zero, for a count the watcher replaces with its default without
# a log line.
normalize_count() {
  local name="$1"
  local fallback="$2"
  local positive="${3:-}"
  local value="${!name}"
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"

  if [[ "${value}" =~ ${WATCHER_COUNT_PATTERN} ]] && { [[ -z "${positive}" ]] || ((10#${value} > 0)); }; then
    printf -v "${name}" '%s' "$((10#${value}))"
    return 0
  fi

  printf -v "${name}" '%s' "${fallback}"
  echo "start-services: ${name}=${value} is not a usable count (decimal digits${positive:+, above zero}); using ${fallback}" >&2
}

clamp_at_least WATCHER_RETRY_MIN_SECONDS
clamp_at_least DRIFT_RETRY_MIN_SECONDS
# The ceilings are floored at their own minimum, not at MIN_SETTING_VALUE: a
# maximum below the minimum makes the cap line drag every backoff back down to it
# on the second failure, which is the same hot loop by a longer route.
clamp_at_least WATCHER_RETRY_MAX_SECONDS WATCHER_RETRY_MIN_SECONDS
clamp_at_least DRIFT_RETRY_MAX_SECONDS DRIFT_RETRY_MIN_SECONDS
clamp_at_least DRIFT_DAEMON_POLL_SECONDS
clamp_at_least DRIFT_DAEMON_WAIT_SECONDS
# Not intervals — a run length and a count — but read by the same bare-word
# comparisons from the same unfiltered environment, and they fail worse than the
# ones above: the supervisor dies on its first pass rather than backing off wrong,
# before the process has run once.
clamp_at_least WATCHER_HEALTHY_RUN_SECONDS
clamp_at_least DRIFT_HEALTHY_RUN_SECONDS
clamp_at_least DRIFT_SHORT_EXIT_ALERT_COUNT

# How long terminate() waits for a signalled process to exit before killing the
# subshell supervising it and returning.
#
# It has to wait at all because this script is the container's PID 1: the
# `wait -n` at the bottom of the file is its last command, so terminate()
# returning is the script exiting, and the kernel SIGKILLs everything left in the
# PID namespace the moment it does. Delivering SIGTERM without waiting for it
# delivers the signal and not the shutdown.
#
# Fifteen seconds because the detector budgets ten to settle its in-flight
# records (settleGracePeriod, k8s-operator/cmd/drift-detector/subscriber.go).
# A cut drain loses those settles: unsettled records go to the next instance,
# which can post one duplicate drift record to Session KV per non-graceful
# restart. The credential runtime is drained after them, on its own budget
# (RUNTIME_DRAIN_SECONDS): it leaves on SIGTERM too.
#
# With the current operator, the only pod that runs this drain is the gateway
# pod, where this script runs in the agent-api-auth native sidecar. That pod's
# grace period is gatewayTerminationGracePeriodSeconds (60s,
# k8s-operator/internal/controller/platformagent_manifests.go), not the 30s
# default. Native sidecars are signalled after the app containers exit and share
# that budget. Today the operator runs the gateway at one replica
# (supportedGatewayReplicas), where Hermes' stop path may spend 40s, so this
# drain gets about 20s. If multi-replica gateways return (#3016), leader_elect.py
# may spend up to 56s (50s drain plus lease release calls), leaving this drain
# about 4s; resizing it is tracked in #3407. An older operator's `combined`
# sidecar keeps the 30s default, which 15s fits. The standalone broker pod
# (CREDENTIAL_PROXY_ROLE=broker) and the exec pod (exec) start no watcher or
# detector, so only the runtime drain below runs there. The poll is whole
# seconds: the drain is bounded by the settle, not by how often it is checked.
readonly SHUTDOWN_DRAIN_SECONDS=15
readonly SHUTDOWN_DRAIN_POLL_SECONDS=1
# The credential runtime's own drain budget. In the combined role the runtime
# leaves on SIGTERM (install_shutdown_handler in
# agents/platform/scripts/credential_proxy.py): it refuses new Chat event pulls,
# keeps the settle routes open for its 3s window so the gateway's acks land,
# hands any unsettled Chat receipt back to Pub/Sub, and exits. Killing it and
# returning, as terminate() once did, delivered the signal and not that
# shutdown, because terminate() returning is PID 1 exiting. Ten seconds is the
# window plus margin, inside a 30s default grace with the Envoy kill after it.
# In the api-proxy role the runtime installs no handler and exits on the
# signal, so the wait there is one poll. The broker and exec roles drain longer
# and wait BROKER_RUNTIME_DRAIN_SECONDS or EXEC_RUNTIME_DRAIN_SECONDS instead
# (below).
readonly RUNTIME_DRAIN_SECONDS=10
# The standalone broker pod's runtime drains longer: it
# refuses new requests and gives those in flight up to credential_proxy.py's own
# SHUTDOWN_DRAIN_SECONDS (30s from the signal, the 3s settle inside it), then
# ends the commands still running, waits its SHUTDOWN_END_WAIT_SECONDS (5s) for
# their answers, and hands the Chat receipts back
# (SHUTDOWN_NACK_TIMEOUT_SECONDS, 2s, per relay; two relays). Forty seconds
# holds those 39s and one poll (tests/test_credential_proxy_drain_budget.py),
# inside the 45s terminationGracePeriodSeconds the operator gives the broker pod
# (credentialProxyTerminationGraceSeconds), Envoy's kill after it.
readonly BROKER_RUNTIME_DRAIN_SECONDS=40
# An exec pod's runtime drains for as long as the longest command it admits:
# credential_proxy.py's EXEC_SHUTDOWN_DRAIN_SECONDS (360s from the signal), then
# its SHUTDOWN_END_WAIT_SECONDS (5s); the exec role starts no Chat relay, so
# nothing is handed back. 370s holds those 365s and one poll
# (tests/test_credential_proxy_drain_budget.py), inside the 380s
# terminationGracePeriodSeconds the operator gives an exec pod
# (credentialProxyExecTierTerminationGraceSeconds), Envoy's kill after it.
readonly EXEC_RUNTIME_DRAIN_SECONDS=370

# Where the watcher keeps its dedup snapshots. Without them the cache starts
# empty on every restart, and an empty cache is not a neutral state: the
# informer's initial LIST replays every event still inside the API server's TTL
# (an hour on GKE by default), so a restart re-reports incidents that were
# already triaged. The supervisor below restarts the watcher in place, which
# makes that a routine occurrence rather than a rare one.
#
# The data volume, not the container's own state directory: that one is a 16Mi
# in-memory emptyDir, so it would lose the cache on exactly the pod restarts
# that matter most. The watcher appends the profile name per cluster, since
# each cluster keeps its own cache and they cannot share a file.
WATCHER_DEDUP_DIR="${WATCHER_DEDUP_DIR:-${CREDENTIAL_PROXY_WORKSPACE_ROOT:-/opt/data}/event-watcher}"

# How long a failure stays suppressed after its last sighting. The window
# SLIDES: every fresh observation pushes the deadline out again, so a workload
# that keeps failing is reported once and then stays quiet. The window only
# expires after a genuine gap, and when it does the incident is rebuilt from
# scratch — new session, new chat thread, count back to 1.
#
# That is why the binary's own 5m default is the wrong value here rather than
# merely a conservative one. The kubelet's image-pull and crash-loop backoffs
# both cap at 300s, so a steadily-failing pod re-reports at almost exactly the
# threshold and clears it or misses it on delivery jitter alone. The customer-
# visible result is the same broken image arriving as an unrelated-looking new
# alert every few minutes, with nothing tying the copies together.
#
# 24h is chosen over anything shorter because a broken deploy is not a
# minutes-scale event. An unresolvable image reference, a missing Secret or a
# node that will not come back stays broken until a human acts, and the useful
# alert cadence for "still broken, nobody has fixed it" is daily, not hourly.
# The cost is the other side of the same coin, and it is real: a failure that
# genuinely clears and returns later the same day is folded into the original
# incident instead of opening a new one, and the agent is not woken for it.
# A fleet whose failures resolve and recur within a shift wants a smaller value.
#
# Overridable because the right value depends on the fleet's failure mix, and
# an operator should not have to rebuild the image to find out.
#
# This and the seven tunables below reach the watcher as flags, so each is
# normalised where it is declared (normalize_duration, normalize_count) against
# a default named once, as WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD is: an unset
# value and an unusable one resolve the same way. The window, the scale-up hold
# and the three counts also refuse zero: validate() rejects a zero window, and
# the watcher replaces the others with its own default without a log line.
readonly WATCHER_DEDUP_WINDOW_DEFAULT=24h
WATCHER_DEDUP_WINDOW="${WATCHER_DEDUP_WINDOW:-${WATCHER_DEDUP_WINDOW_DEFAULT}}"
normalize_duration WATCHER_DEDUP_WINDOW "${WATCHER_DEDUP_WINDOW_DEFAULT}" positive

# Leading-edge debounce for the crash-loop family: how many times kubelet must
# report the same BackOff before it is treated as an incident rather than a
# startup race that will clear on its own. Passed explicitly even though it
# matches the binary's own default, because the value is the kind of thing an
# operator tunes per install — a cluster with slow-starting workloads wants it
# higher — and threading it through an env var means doing so does not require
# rebuilding the image. Set to 1, with WATCHER_SETTLE at 0, to restore firing
# on the first event: the settle gate below runs after this count.
readonly WATCHER_BACKOFF_MIN_COUNT_DEFAULT=3
WATCHER_BACKOFF_MIN_COUNT="${WATCHER_BACKOFF_MIN_COUNT:-${WATCHER_BACKOFF_MIN_COUNT_DEFAULT}}"
normalize_count WATCHER_BACKOFF_MIN_COUNT "${WATCHER_BACKOFF_MIN_COUNT_DEFAULT}" positive

# The same debounce for the half of the image-pull family that self-clears —
# registry rate limits, 5xx, connection timeouts. Only failures the watcher
# positively recognises as transient are held; a bad tag, and any wording the
# classifier does not recognise, still fire on the first event. Worth tuning
# separately from the crash-loop value: an install pulling from a rate-limited
# public registry wants it higher, and one where every pull is from a private
# mirror will rarely see it apply at all. Set to 1 to disable.
readonly WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT_DEFAULT=3
WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT="${WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT:-${WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT_DEFAULT}}"
normalize_count WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT "${WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT_DEFAULT}" positive

# The backstop for FailedScheduling when cluster-autoscaler has recorded no
# verdict on the pod: five failed scheduling attempts, with
# WATCHER_FAILEDSCHEDULING_MIN_SPAN below on top, because the scheduler
# retries on every cluster change and the count alone climbs in seconds.
# The autoscaler's own events take precedence over it: a
# NotTriggerScaleUp on the pod fires at any count, a TriggeredScaleUp holds at
# any count for WATCHER_SCALEUP_HOLD, and on a cluster with an autoscaler one
# or the other arrives seconds after the pod's first attempt. Both are in the
# --reason list below so the watcher reads them; neither is forwarded. Set to
# 1, with WATCHER_FAILEDSCHEDULING_MIN_SPAN=0, to fire on the first event when
# no verdict is on record.
readonly WATCHER_FAILEDSCHEDULING_MIN_COUNT_DEFAULT=5
WATCHER_FAILEDSCHEDULING_MIN_COUNT="${WATCHER_FAILEDSCHEDULING_MIN_COUNT:-${WATCHER_FAILEDSCHEDULING_MIN_COUNT_DEFAULT}}"
normalize_count WATCHER_FAILEDSCHEDULING_MIN_COUNT "${WATCHER_FAILEDSCHEDULING_MIN_COUNT_DEFAULT}" positive

# How long such a FailedScheduling has to have lasted, by the event's own first
# and last sighting, before the count backstop passes it. The count alone
# climbs in seconds while a node scale-down drains a node: no verdict is
# recorded, the scheduler retries the evicted pod's replacement on every
# change, and it is placed seconds later. A pod still stuck is sighted again
# within the scheduler's five-minute flush and fires then. A Go duration
# (2m, 90s); anything else falls back to the default. Set to 0 to switch it
# off.
readonly WATCHER_FAILEDSCHEDULING_MIN_SPAN_DEFAULT=2m
WATCHER_FAILEDSCHEDULING_MIN_SPAN="${WATCHER_FAILEDSCHEDULING_MIN_SPAN:-${WATCHER_FAILEDSCHEDULING_MIN_SPAN_DEFAULT}}"
normalize_duration WATCHER_FAILEDSCHEDULING_MIN_SPAN "${WATCHER_FAILEDSCHEDULING_MIN_SPAN_DEFAULT}"

# How long a TriggeredScaleUp on a pod holds its FailedScheduling events,
# measured from the pod's first TriggeredScaleUp to the FailedScheduling's own
# last sighting, so the autoscaler's retries do not extend it. A ceiling on the
# hold, not a delay on the alert: 15m is cluster-autoscaler's default
# node-provision timeout, and a pod still pending past it is reported at any
# count and span whatever the autoscaler last said. Raise it on a cluster whose node
# pools take longer to provision.
readonly WATCHER_SCALEUP_HOLD_DEFAULT=15m
WATCHER_SCALEUP_HOLD="${WATCHER_SCALEUP_HOLD:-${WATCHER_SCALEUP_HOLD_DEFAULT}}"
normalize_duration WATCHER_SCALEUP_HOLD "${WATCHER_SCALEUP_HOLD_DEFAULT}" positive

# The Event.Reason values the watcher forwards, and the two cluster-autoscaler
# verdicts it reads for the FailedScheduling gate and never forwards. The
# list replaces the binary's own default (defaultReasons in filter.go). The
# second line is Config Connector's reconcile failures, as its monitoring
# guide lists them: a managed resource that cannot apply records one of
# these on the object and nothing else, so without them the event path
# never hears of it. Its normal states (Updating, UpToDate, Deleting,
# Deleted) are not on the list.
readonly EVENT_WATCHER_REASONS=Failed,FailedToDrainNode,CrashLoopBackOff,BackOff,ImagePullBackOff,ErrImagePull,OOMKilled,FailedScheduling,TriggeredScaleUp,NotTriggerScaleUp,\
UpdateFailed,DeleteFailed,DependencyNotReady,DependencyNotFound,DependencyInvalid,ManagementConflict,Unmanaged,PreActuationTransformFailed,PostActuationTransformFailed

# The settle period: how long a failure in the settle family (the crash-loop
# family, FailedMount, Unhealthy, a Failed saying "host IP unknown" or
# that a deleted pod's etc-hosts is missing; the reasons kubelet re-emits
# while they last; and Config Connector's DependencyNotReady and Unmanaged)
# has to have lasted, by the event's own first and last sighting, before
# the watcher forwards it. It
# runs after the count debounces above: a failure has to have repeated AND
# lasted. A BackOff that clears inside it, kubelet warming its object cache on
# a fresh Autopilot node, is not forwarded; a real crash loop crosses it on
# its fourth or fifth back-off and is forwarded with its first sighting kept.
# Never applied to OOMKilled, the image-pull family or FailedScheduling, which
# have gates of their own. Set to 0 to switch it off.
readonly WATCHER_SETTLE_DEFAULT=2m
WATCHER_SETTLE="${WATCHER_SETTLE:-${WATCHER_SETTLE_DEFAULT}}"
normalize_duration WATCHER_SETTLE "${WATCHER_SETTLE_DEFAULT}"

# How long after its last sighting an incident whose alert went out is reported
# quiet: the watcher sends the Session KV server one k8s-event-followup inject
# for it, which lands in the alert's thread saying the object has emitted
# nothing since, so a card read hours later says what was true when. Silence,
# not recovery: the watcher reads events, and of a Pod only its owner, never
# its state, and a deleted pod goes as quiet as a recovered one. Past kubelet's 5m back-off
# ceiling with margin, so a crash loop still going is never reported quiet
# between two of its back-offs. Set to 0 to send none.
readonly WATCHER_QUIET_AFTER_DEFAULT=15m
WATCHER_QUIET_AFTER="${WATCHER_QUIET_AFTER:-${WATCHER_QUIET_AFTER_DEFAULT}}"
normalize_duration WATCHER_QUIET_AFTER "${WATCHER_QUIET_AFTER_DEFAULT}"

# Whether to hold the FailedScheduling an Autopilot cluster emits for GKE's own
# system pods once it has scaled itself to zero nodes — kube-dns, metrics-server,
# rule-evaluator and the rest, left Pending by design on a cluster with no user
# workloads. NAP rules on none of them, so without the hold they cross
# WATCHER_FAILEDSCHEDULING_MIN_COUNT every time and open a Critical card each
# master upgrade, which renames their pods. Reaches Autopilot clusters only --
# zero nodes on a Standard cluster is a fault and still fires. Set to false on a
# fleet where a scaled-to-zero Autopilot cluster is itself the thing you want
# reported.
# Named once: an unset value and an unrecognised one have to resolve the same
# way, and stating `true` on both lines below lets them drift into disagreeing.
readonly WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD_DEFAULT=true
WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD="${WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD:-${WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD_DEFAULT}}"
normalize_boolean WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD "${WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD_DEFAULT}"

# Alert-exclude rules: a JSON list, passed to the watcher as it is. Events a
# rule matches open no incident, while their clusters stay in scope for reads.
# Not normalised here: the watcher parses the list, and a malformed one is
# logged as an ALERT and ignored there, so it never stops the watcher.
WATCHER_ALERT_EXCLUDE="${WATCHER_ALERT_EXCLUDE:-}"
# The file the operator mounts with the same list. The watcher reads it again
# every minute, so a change to the rules applies without a restart. When it is
# set, the list above is not passed: the watcher refuses both.
WATCHER_ALERT_EXCLUDE_FILE="${WATCHER_ALERT_EXCLUDE_FILE:-}"
# ComputeClass capacity-metrics poll config (ccc-watch.json, default off when
# absent or malformed) and operator hold file (hold.json). Both are hot-reloaded
# by the watcher from ConfigMaps mounted without subPath.
WATCHER_CCC_WATCH_CONFIG_FILE="${WATCHER_CCC_WATCH_CONFIG_FILE:-}"
WATCHER_HOLD_FILE="${WATCHER_HOLD_FILE:-}"

# The credential-proxy image's interpreter: the python base image's own
# Python, with the packages deploy/docker/credential-proxy-requirements.txt
# pins installed into it. The two proxy scripts (wif_credentials.py and
# credential_proxy.py) start on the standard library alone and import the
# client libraries where a relay or a pool needs them; the audit-report store
# listener runs under uvicorn and verifies with cryptography. Named once
# because a wrong path here is a container that exits 127 with one line of
# output and no indication of which of the three callers below asked for it.
PROXY_PYTHON="${PROXY_PYTHON:-/usr/local/bin/python3}"

runtime_pid=""
envoy_pid=""
watcher_pid=""
drift_pid=""
store_pid=""
findings_pid=""
revocations_pid=""

# Shut down every supervised process and the subshell supervising it, given the
# supervisors' pids. Three things here are load-bearing and none is obvious: what
# gets signalled, that the wait exists at all, and what the wait watches.
#
# **Signal both, per supervisor.** The supervised process needs SIGTERM because it
# is the one with shutdown work to do. The supervisor needs it because otherwise
# its `while true` loop simply goes round again: the process exits, the loop
# computes `ran`, logs, and reaches its backoff `sleep`, and once that sleep
# elapses it launches a *replacement* underneath this very function. Its
# `trap 'exit 0' TERM` is deferred by bash until the foreground process returns,
# so signalling the two together costs the supervised process nothing -- it still
# gets its full shutdown, and the supervisor then leaves the loop instead of
# restarting it.
#
# Signalling the supervisor is not the same as ending it, which is why the kill
# is at the bottom rather than here. Ending the subshell reparents the process it
# launched to PID 1, after which `pkill -P` on the dead subshell's pid matches
# nothing; the process never sees SIGTERM and is SIGKILLed when this script exits.
#
# **The wait**, because a SIGTERM this script does not outlive is not a shutdown.
# The drift-detector's handler NACKs the records it has not finished with so that
# they redeliver rather than each costing a duplicate inject, and the watcher's
# writes its dedup snapshot so that a restart does not replay every event still
# inside the API server's TTL; the audit-report store's uvicorn finishes the
# requests it is serving, so a write is not cut between its temp file and the
# rename. Each can take seconds; this script exits milliseconds
# after terminate() returns, and takes the PID namespace with it.
#
# **The wait watches the supervisors, not their children.** With the trap above, a
# supervisor exits only once its foreground process has returned, so its own exit
# is the completion signal and it arrives no earlier -- whereas its child set goes
# empty in the instant between the process returning and the trap running, which
# is a break before the loop has actually been left. Bash reaps its own background
# jobs, so `kill -0` on an exited supervisor fails rather than finding a zombie.
#
# **The bottom kill is SIGKILL**, and only reached when the budget ran out. A
# second SIGTERM would be deferred by the trap exactly as the first one was, so it
# could not end a supervisor whose process is ignoring the signal -- which is the
# only state a supervisor can still be in by the time the loop above gives up.
drain_supervised() {
  # The budget is the first argument, never read from the environment:
  # spec.deployment.env reaches this container unfiltered, and a variable
  # would have made the supervisors' drain a knob nothing documents.
  local budget="$1"
  shift
  local pid

  for pid in "$@"; do
    pkill -TERM -P "${pid}" 2>/dev/null || true
    kill -TERM "${pid}" 2>/dev/null || true
  done

  wait_for_exit "${budget}" "$@"
}

# Wait until every pid is gone or the budget runs out, then SIGKILL whatever
# is left: the second half of drain_supervised and of drain_runtime.
wait_for_exit() {
  local budget="$1"
  shift
  local pid
  local waited=0
  local running

  while [[ "${waited}" -lt "${budget}" ]]; do
    running=""
    for pid in "$@"; do
      if kill -0 "${pid}" 2>/dev/null; then
        running=yes
        break
      fi
    done
    [[ -n "${running}" ]] || break
    sleep "${SHUTDOWN_DRAIN_POLL_SECONDS}"
    waited=$((waited + SHUTDOWN_DRAIN_POLL_SECONDS))
  done

  for pid in "$@"; do
    kill -KILL "${pid}" 2>/dev/null || true
  done
}

# SIGTERM the credential runtime alone and wait for it. Not drain_supervised:
# that sweeps the pid's children first, and the runtime's children are the
# brokered commands in flight (kubectl, git, gh, gcloud, each in its own
# session), which the runtime lets finish: in the broker and exec roles it
# drains them for up to SHUTDOWN_DRAIN_SECONDS or EXEC_SHUTDOWN_DRAIN_SECONDS
# and ends the rest itself, with an answer; in the other roles its exec route
# stays open for the settle window, and one still running when the runtime
# exits dies with the pod. A sweep would end them at the first instant of the
# stop.
drain_runtime() {
  local budget="$1"
  local pid="$2"

  kill -TERM "${pid}" 2>/dev/null || true
  wait_for_exit "${budget}" "${pid}"
}

terminate() {
  trap - EXIT INT TERM

  local supervisors=()
  [[ -z "${watcher_pid}" ]] || supervisors+=("${watcher_pid}")
  [[ -z "${drift_pid}" ]] || supervisors+=("${drift_pid}")
  [[ -z "${store_pid}" ]] || supervisors+=("${store_pid}")
  [[ -z "${findings_pid}" ]] || supervisors+=("${findings_pid}")
  [[ -z "${revocations_pid}" ]] || supervisors+=("${revocations_pid}")
  # One shared drain budget, not one each: the three run concurrently and the pod's
  # grace period does not grow with the number of processes in the container.
  [[ "${#supervisors[@]}" -eq 0 ]] || drain_supervised "${SHUTDOWN_DRAIN_SECONDS}" "${supervisors[@]}"

  # Drained, not just signalled: see RUNTIME_DRAIN_SECONDS and drain_runtime.
  local runtime_budget="${RUNTIME_DRAIN_SECONDS}"
  case "${CREDENTIAL_PROXY_ROLE}" in
    broker) runtime_budget="${BROKER_RUNTIME_DRAIN_SECONDS}" ;;
    exec) runtime_budget="${EXEC_RUNTIME_DRAIN_SECONDS}" ;;
  esac
  [[ -z "${runtime_pid}" ]] || drain_runtime "${runtime_budget}" "${runtime_pid}"
  [[ -z "${envoy_pid}" ]] || kill "${envoy_pid}" 2>/dev/null || true
}
trap terminate EXIT INT TERM

# What ended the container, said before it ends. Only the credential path's
# two processes are waited on at the foot of this script, and when one of them
# exits nothing else says which or how: the broker's own log stops mid-request
# and Envoy's says nothing. A status over SIGNAL_EXIT_BASE is a signal; 137 is
# SIGKILL, which is the kernel's OOM killer or the kubelet, and the container's
# lastState (`OOMKilled`) says which. Under cgroup v2 the kubelet sets
# memory.oom.group, so an OOM kill takes this script down with the process it
# was for, and then no line is written at all: a restart with OOMKilled in
# lastState and no line here is that case, and the broker's own memory
# high-water lines before it are the record of what it held (#4315).
report_credential_path_exit() {
  local ended_pid="$1"
  local status="$2"
  local name="a credential-path process"
  if [[ -z "${ended_pid}" && "${status}" -gt "${SIGNAL_EXIT_BASE}" ]]; then
    # Nothing was waited for: the signal was this script's, the kubelet's
    # stop, and `terminate` has already ended the credential-path processes
    # for it (both in the broker role; the runtime alone in api-proxy).
    echo "start-services: stopped by signal $((status - SIGNAL_EXIT_BASE)) (exit status ${status}) before a credential-path process exited; the container ends" >&2
    return "${status}"
  fi
  if [[ -n "${ended_pid}" && "${ended_pid}" == "${runtime_pid}" ]]; then
    name="the credential runtime"
  elif [[ -n "${ended_pid}" && -n "${envoy_pid}" && "${ended_pid}" == "${envoy_pid}" ]]; then
    name="envoy"
  fi
  if [[ "${status}" -gt "${SIGNAL_EXIT_BASE}" ]]; then
    echo "start-services: ${name} (pid ${ended_pid}) was killed by signal $((status - SIGNAL_EXIT_BASE)) (exit status ${status}); the container ends" >&2
  else
    echo "start-services: ${name} (pid ${ended_pid}) exited with status ${status}; the container ends" >&2
  fi
  # Handed back so that, as the script's last command, the status it reports
  # is the status the container exits with.
  return "${status}"
}

# Workload Identity Federation, when the proxy shares a pod with the shell
# sandbox. It has to run before anything that authenticates to GCP: the
# credential runtime's bootstrap command is `gcloud container clusters
# get-credentials`, and gcloud reads CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE at
# invocation. A no-op in the standalone placement, where the metadata server
# still answers. Not backgrounded and not tolerant of failure — a container that
# comes up without an identity serves nothing but errors.
write_wif_credentials() {
  "${PROXY_PYTHON}" /opt/defaults/scripts/wif_credentials.py
}

start_credential_runtime() {
  # The role reaches the runtime as the environment variable it already reads
  # (resolve_role), not as a flag: one spelling, and a container that sets the
  # variable without going through this script still gets the role it asked for.
  #
  # Envoy is already running (it starts first), and its pid goes to the runtime
  # here, set by this script alone and over any value the environment carries:
  # the runtime believes a Unix-socket peer's address header only from that pid
  # (EnvoyPeerCheck in credential_proxy.py), and refuses every socket request
  # when it is empty, as it is in the api-proxy role, which runs no Envoy.
  CREDENTIAL_PROXY_ENVOY_PID="${envoy_pid}" "${PROXY_PYTHON}" /opt/defaults/scripts/credential_proxy.py &
  runtime_pid=$!
}

# How many times `address: <needle>` occurs in a file, counting occurrences
# rather than lines so that two listeners written on one line count as two.
count_listener_addresses() {
  local file=$1 needle=$2
  { grep -o -F "address: ${needle}" "${file}" || true; } | wc -l
}

# Render the baked Envoy config with every listener rebound from loopback to
# the given address, into the given path, and refuse a render that left any
# listener behind. The config carries two listeners, the credentialed one and
# the readiness probe's; a render that moved one and not the other would start
# an Envoy whose probe, or whose callers, reach a port bound to loopback in a
# Pod nothing else can reach, which reads as a hang or as never Ready. So the
# check is a count: as many listener lines name the address afterwards as
# named loopback before, and at least one did.
render_envoy_config() {
  local source=$1 rendered=$2 address=$3
  local expected rewritten
  sed "s|address: ${ENVOY_LOOPBACK_ADDRESS//./\\.}|address: ${address}|" "${source}" >"${rendered}"
  expected=$(count_listener_addresses "${source}" "${ENVOY_LOOPBACK_ADDRESS}")
  rewritten=$(count_listener_addresses "${rendered}" "${address}")
  if [[ "${expected}" -eq 0 || "${rewritten}" -ne "${expected}" ]]; then
    echo "start-services: rewrote ${rewritten} of ${expected} Envoy listener addresses from ${ENVOY_LOOPBACK_ADDRESS} to ${address}; refusing to start Envoy with a listener still bound to loopback" >&2
    return 1
  fi
}

start_envoy() {
  # The baked config binds 127.0.0.1, which is the access control for as long as
  # the broker is a sidecar in the agent's Pod. When the operator puts the broker
  # in a Pod of its own the listeners have to accept the Pod IP, and the config
  # is baked into the image rather than rendered by the operator -- so the lines
  # that have to differ are substituted here rather than by shipping two configs
  # that would drift. The value is checked against a character class first: it
  # reaches sed, and sed would happily accept a replacement carrying its own
  # delimiter or newline.
  local envoy_config=/etc/envoy/envoy-credential-proxy.yaml
  if [[ -n "${CREDENTIAL_PROXY_ENVOY_ADDRESS:-}" ]]; then
    if [[ ! "${CREDENTIAL_PROXY_ENVOY_ADDRESS}" =~ ^[0-9a-fA-F.:]+$ ]]; then
      echo "CREDENTIAL_PROXY_ENVOY_ADDRESS is not an IP address" >&2
      exit 1
    fi
    local rendered=/tmp/envoy-credential-proxy.yaml
    render_envoy_config "${envoy_config}" "${rendered}" "${CREDENTIAL_PROXY_ENVOY_ADDRESS}" || exit 1
    envoy_config="${rendered}"
  fi
  /usr/local/bin/envoy --config-path "${envoy_config}" --log-level info &
  envoy_pid=$!
}

# The emergency stop, written by the operator from the PlatformAgent's
# spec.harness.eventWatcher.enabled. Unset means enabled, so that an install
# whose operator predates the field keeps watching rather than going quiet on
# upgrade.
#
# Only a recognised falsey value disables the watcher; anything else unrecognised
# leaves it running and says so. Not for the CR path — `enabled` is a strict
# boolean there and admission rejects anything else before it reaches this
# script — but for the ways a value gets here without passing through the CRD: a
# hand-edited Deployment during an incident, and a container image paired with
# an operator that spells the value differently than this release expects.
#
# It fails towards watching because the two mistakes do not cost the same. A
# value that stops event ingestion is invisible — the container stays Ready, the
# log says nothing more, and the fleet simply never reports another incident —
# while one that leaves the watcher running is obvious the moment the next event
# arrives.
event_watcher_disabled() {
  case "${EVENT_WATCHER_ENABLED:-true}" in
    [Ff][Aa][Ll][Ss][Ee] | 0 | [Nn][Oo] | [Oo][Ff][Ff]) return 0 ;;
    [Tt][Rr][Uu][Ee] | 1 | [Yy][Ee][Ss] | [Oo][Nn]) return 1 ;;
    *)
      echo "start-services: EVENT_WATCHER_ENABLED=${EVENT_WATCHER_ENABLED:-} is not a recognised boolean; starting the k8s-event-watcher anyway. Use 'false' to disable it." >&2
      return 1
      ;;
  esac
}

start_event_watcher() {
  if event_watcher_disabled; then
    # Loud, and worded so it cannot be mistaken for the ALERT lines below: those
    # mean the watcher tried and failed, this one means somebody turned it off.
    # The pod log is where a reader of the container finds that out — the
    # readiness probe covers only the credential proxy, so a container with no
    # watcher in it looks exactly like a healthy one from outside.
    echo "start-services: k8s-event-watcher is DISABLED by configuration (EVENT_WATCHER_ENABLED=${EVENT_WATCHER_ENABLED:-}) — NO cluster events are being watched and no autonomous triage sessions will start. Set spec.harness.eventWatcher.enabled=true on the PlatformAgent to start watching again." >&2
    return 0
  fi

  # Flags are set here rather than passed as container arguments: they describe
  # how processes inside this container reach each other over loopback, which is
  # implementation detail rather than deployment configuration. The one value
  # that varies per install — the cluster's name — comes from the operator via
  # EVENT_WATCHER_CLUSTER_NAME, which it always sets. No default is applied
  # here on purpose: guessing a name would mislabel every payload and metric,
  # so an unset value should fail loudly in the watcher's own validation.
  #
  # --token-env names SESSION_KV_API_KEY rather than API_SERVER_KEY: the latter
  # is the loopback sentinel `cluster-internal-trusted`, which authenticates
  # nothing. The watcher refuses to start when the named variable is empty,
  # which is the behaviour we want — the Session KV server fails closed too.

  # Said once, up front, and in terms of the consequence: the watcher's own
  # error ("bearer token env var ... is empty") names a variable, not what
  # stops working, and it only reaches the ALERT below after three short exits.
  # An install upgraded from before this key existed is exactly the case that
  # lands here — see the backfill in upgrade.sh.
  if [ -z "${SESSION_KV_API_KEY:-}" ]; then
    echo "start-services: ALERT SESSION_KV_API_KEY is empty, so k8s-event-watcher cannot authenticate to the Session KV server and will exit on every start — NO cluster events are being watched. Add the key to the agent Secret (upgrade.sh backfills it; the chart and the Terraform composition generate it on a fresh install) and restart the pod." >&2
  fi

  # An empty value disables persistence, which is what should happen if the
  # directory cannot be created: the watcher still dedups in memory, and losing
  # snapshots must not cost us the watcher itself. Creating it here rather than
  # in the watcher keeps the failure at startup, where it is logged once,
  # instead of on every snapshot tick.
  dedup_persist=""
  if mkdir -p "${WATCHER_DEDUP_DIR}" 2>/dev/null; then
    dedup_persist="${WATCHER_DEDUP_DIR}/dedup.json"
  else
    echo "start-services: cannot create ${WATCHER_DEDUP_DIR}; the dedup cache will not survive a watcher restart, so recent incidents may be reported twice" >&2
  fi

  # Where the watcher serves Prometheus metrics, passed as --metrics-addr. The
  # port arrives from the operator in EVENT_WATCHER_METRICS_PORT rather than
  # being a constant here like KV_DAEMON_PORT, because unlike the daemon address
  # it is reachable from outside the pod: the operator declares the container
  # port, the NetworkPolicy rule that admits the managed-Prometheus collector,
  # and the port the chart's PodMonitoring scrapes, so the number has one home
  # and the listener cannot drift from the declarations that make it
  # reachable. The operator reserves the name, so spec.deployment.env cannot
  # move it either. Unset means no listener: an older operator that declares no
  # port gets the watcher it had, not one bound to a port nothing can reach.
  #
  # Checked to be a port and said out loud, for the same two writers the
  # EVENT_WATCHER_ENABLED gate above names: a hand-edited Deployment, and an
  # image paired with an operator that spells the value differently. A value
  # that is not a port opens nothing and says so; a port other than the one
  # the operator declares would bind fine while the container port, the policy
  # and the PodMonitoring still point at the declared one, so the address is
  # logged here and by the watcher, and a scrape target that is down has a line
  # to be read against.
  metrics_addr=""
  case "${EVENT_WATCHER_METRICS_PORT:-}" in
    "") ;;
    *[!0-9]*)
      echo "start-services: EVENT_WATCHER_METRICS_PORT=${EVENT_WATCHER_METRICS_PORT} is not a port number; the k8s-event-watcher opens no /metrics listener" >&2
      ;;
    *)
      if [ "${EVENT_WATCHER_METRICS_PORT}" -ge 1 ] && [ "${EVENT_WATCHER_METRICS_PORT}" -le 65535 ]; then
        metrics_addr=":${EVENT_WATCHER_METRICS_PORT}"
        echo "start-services: k8s-event-watcher /metrics listener on ${metrics_addr}" >&2
      else
        echo "start-services: EVENT_WATCHER_METRICS_PORT=${EVENT_WATCHER_METRICS_PORT} is outside 1-65535; the k8s-event-watcher opens no /metrics listener" >&2
      fi
      ;;
  esac

  alert_exclude_arg=(--alert-exclude="${WATCHER_ALERT_EXCLUDE}")
  if [ -n "${WATCHER_ALERT_EXCLUDE_FILE}" ]; then
    alert_exclude_arg=(--alert-exclude-file="${WATCHER_ALERT_EXCLUDE_FILE}")
  fi

  # Opt-in scope ConfigMap discovery: inert until all three files are named
  # in the container's environment. Management project and cluster location
  # travel beside them when set.
  scope_args=()
  if [[ -n "${KUBEAGENTS_SCOPE_FILE:-}" && -n "${KUBEAGENTS_RESOLVED_SCOPE_FILE:-}" && -n "${KUBEAGENTS_SCOPE_CLUSTERS_FILE:-}" ]]; then
    scope_args+=(
      --scope-file="${KUBEAGENTS_SCOPE_FILE}"
      --resolved-scope-file="${KUBEAGENTS_RESOLVED_SCOPE_FILE}"
      --scope-clusters-file="${KUBEAGENTS_SCOPE_CLUSTERS_FILE}"
    )
  elif [[ -n "${KUBEAGENTS_SCOPE_FILE:-}" || -n "${KUBEAGENTS_RESOLVED_SCOPE_FILE:-}" || -n "${KUBEAGENTS_SCOPE_CLUSTERS_FILE:-}" ]]; then
    echo "start-services: partial scope ConfigMap env (need KUBEAGENTS_SCOPE_FILE, KUBEAGENTS_RESOLVED_SCOPE_FILE, and KUBEAGENTS_SCOPE_CLUSTERS_FILE); leaving scope discovery off" >&2
  fi
  if [[ -n "${KUBEAGENTS_MANAGEMENT_PROJECT:-}" ]]; then
    scope_args+=(--management-project="${KUBEAGENTS_MANAGEMENT_PROJECT}")
    if [[ -n "${EVENT_WATCHER_CLUSTER_LOCATION:-}" && -n "${EVENT_WATCHER_CLUSTER_NAME:-}" ]]; then
      scope_args+=(--cluster-location="${EVENT_WATCHER_CLUSTER_LOCATION}")
    fi
  fi

  (
    # Leave the loop on SIGTERM instead of going round it again. bash runs a trap
    # between commands, so this one is deferred until the foreground watcher below
    # returns -- which is what makes it safe to signal the watcher and its
    # supervisor at the same time: the watcher gets its full shutdown, and the
    # supervisor then exits rather than reaching the backoff `sleep` and starting
    # a replacement underneath terminate()'s drain. See drain_supervised.
    trap 'exit 0' TERM
    delay="${WATCHER_RETRY_MIN_SECONDS}"
    consecutive=0
    while true; do
      started=$SECONDS
      /usr/local/bin/k8s-event-watcher \
        --cluster-name="${EVENT_WATCHER_CLUSTER_NAME:-}" \
        --profiles-dir="${CREDENTIAL_PROXY_WORKSPACE_ROOT:-/opt/data}/profiles" \
        --data-volume="${CREDENTIAL_PROXY_WORKSPACE_ROOT:-/opt/data}" \
        --dedup-persist="${dedup_persist}" \
        --dedup-window="${WATCHER_DEDUP_WINDOW}" \
        --metrics-addr="${metrics_addr}" \
        --in-cluster \
        --daemon-url="${KV_DAEMON_URL}" \
        --gateway-url="${AGENT_GATEWAY_URL}" \
        --token-env=SESSION_KV_API_KEY \
        --owner=platform \
        --reason="${EVENT_WATCHER_REASONS}" \
        --backoff-min-count="${WATCHER_BACKOFF_MIN_COUNT}" \
        --imagepull-transient-min-count="${WATCHER_IMAGEPULL_TRANSIENT_MIN_COUNT}" \
        --failedscheduling-min-count="${WATCHER_FAILEDSCHEDULING_MIN_COUNT}" \
        --failedscheduling-min-span="${WATCHER_FAILEDSCHEDULING_MIN_SPAN}" \
        --scaleup-hold="${WATCHER_SCALEUP_HOLD}" \
        --settle="${WATCHER_SETTLE}" \
        --quiet-after="${WATCHER_QUIET_AFTER}" \
        --autopilot-scale-to-zero-hold="${WATCHER_AUTOPILOT_SCALE_TO_ZERO_HOLD}" \
        --ccc-watch-config-file="${WATCHER_CCC_WATCH_CONFIG_FILE:-}" \
        --hold-file="${WATCHER_HOLD_FILE:-}" \
        ${scope_args[@]+"${scope_args[@]}"} \
        "${alert_exclude_arg[@]}" || true
      ran=$(( SECONDS - started ))

      # A run long enough to have synced and served is treated as a fresh
      # start, so an occasional crash after hours of work does not inherit a
      # backoff earned days earlier. Anything shorter is a failure to start.
      if [[ "${ran}" -ge "${WATCHER_HEALTHY_RUN_SECONDS}" ]]; then
        delay="${WATCHER_RETRY_MIN_SECONDS}"
        consecutive=0
      else
        consecutive=$(( consecutive + 1 ))
      fi

      echo "start-services: k8s-event-watcher exited after ${ran}s (consecutive short exits: ${consecutive}); retrying in ${delay}s" >&2
      if [[ "${consecutive}" -ge 3 ]]; then
        # Loud, greppable, and states the consequence rather than the symptom.
        # Nothing else reports this: the container stays Ready by design, so a
        # watcher that can never start is otherwise indistinguishable from a
        # fleet with no incidents.
        echo "start-services: ALERT k8s-event-watcher has failed to start ${consecutive} times in a row — NO cluster events are being watched" >&2
      fi

      sleep "${delay}"
      # Exponential, capped: a permanent failure (bad RBAC, missing profiles
      # directory) should not hammer the API server every 10s forever.
      delay=$(( delay * 2 ))
      [[ "${delay}" -le "${WATCHER_RETRY_MAX_SECONDS}" ]] || delay="${WATCHER_RETRY_MAX_SECONDS}"
    done
  ) &
  watcher_pid=$!
}

# Whether the drift detector starts, written by the operator from the
# PlatformAgent's spec.harness.driftDetector.enabled.
#
# Unset means NOT started, which is the opposite of event_watcher_disabled
# above, and the asymmetry is the point rather than an oversight. The watcher
# needs nothing an install does not already have, so an install that says
# nothing should keep watching. The detector reads a Pub/Sub subscription that
# exists only where the drift-pubsub Terraform module was applied, so an
# install that says nothing has no subscription to read: starting it there
# gives a process that stays up and retries a failing pull for the life of the
# pod, filling the pod log without ever being able to work. It does not exit, so
# the supervisor below never sees it fail and the pod stays Ready throughout.
#
# It therefore fails towards not starting, including on a value it does not
# recognise, where the watcher's equivalent fails towards running. The two
# mistakes are not symmetric here either: a detector that stays off costs an
# install what it had before this feature existed, and one that starts without
# a subscription costs it a permanently failing process.
drift_detector_enabled() {
  case "${DRIFT_DETECTOR_ENABLED:-false}" in
    [Tt][Rr][Uu][Ee] | 1 | [Yy][Ee][Ss] | [Oo][Nn]) return 0 ;;
    [Ff][Aa][Ll][Ss][Ee] | 0 | [Nn][Oo] | [Oo][Ff][Ff]) return 1 ;;
    *)
      echo "start-services: DRIFT_DETECTOR_ENABLED=${DRIFT_DETECTOR_ENABLED:-} is not a recognised boolean; the drift-detector will NOT start and out-of-band changes will not be reported. Use 'true' to enable it." >&2
      return 1
      ;;
  esac
}

# Whether to pass --log-dropped, which prints one line per record the classifier
# refuses (logDroppedRecord, k8s-operator/cmd/drift-detector/subscriber.go).
# Off unless asked for, and the flag's own default says why: the post-sink
# stream runs 1 to 10 records a second and is about 98% system tier, so leaving
# it on copies very nearly the whole audit stream into the pod log.
#
# Two readers want it on for a shift rather than forever. An operator working
# out why a change of theirs never arrived needs the reason the filter gave;
# the eval install needs it to tell "the classifier refused this record" from
# "nothing reached the detector at all", which are the same silence otherwise
# and which a drift eval has to report differently — the first is the pipeline
# regressing, the second is the ingress down. A per-install variable rather
# than a PlatformAgent field for that reason: it is a log level someone turns
# up and back down, not a property of the agent the operator reconciles.
#
# Unlike DRIFT_DETECTOR_ENABLED this fails towards off silently on a value it
# does not recognise. The cost of being wrong is log volume, and a warning
# about it on every pod start would be noisier than the mistake.
drift_detector_log_dropped() {
  case "${DRIFT_DETECTOR_LOG_DROPPED:-false}" in
    [Tt][Rr][Uu][Ee] | 1 | [Yy][Ee][Ss] | [Oo][Nn]) return 0 ;;
    *) return 1 ;;
  esac
}

# Block until the Session KV server accepts a connection, or the deadline
# passes. A plain TCP connect rather than a GET /healthz: the detector makes
# that request itself and acts on the answer, and what is being waited for here
# is only the thing it cannot act on usefully — a daemon that is not listening
# yet because the container it runs in has not got there. A daemon that is
# listening and answers wrongly is a real incompatibility, and the detector's
# refusal to start, and eventually the ALERT, are the right report of it.
#
# Bash's /dev/tcp rather than curl: the image has no curl.
#
# Returning after the deadline rather than giving up on the detector: a wait
# that outlived its usefulness should not be the reason drift goes undetected,
# and every failure path after this point is already reported.
wait_for_drift_daemon() {
  local waited=0
  while [[ "${waited}" -lt "${DRIFT_DAEMON_WAIT_SECONDS}" ]]; do
    if (exec 3<>"/dev/tcp/${KV_DAEMON_HOST}/${KV_DAEMON_PORT}") 2>/dev/null; then
      return 0
    fi
    sleep "${DRIFT_DAEMON_POLL_SECONDS}"
    waited=$((waited + DRIFT_DAEMON_POLL_SECONDS))
  done

  # Said once, and not as an ALERT: the supervisor's own ALERT is the report of
  # a detector that cannot start, and this line is the context for it — whether
  # the daemon was ever there matters when reading the exits that follow.
  echo "start-services: the Session KV server at ${KV_DAEMON_URL} was not listening after ${DRIFT_DAEMON_WAIT_SECONDS}s; starting drift-detector anyway" >&2
  return 0
}

start_drift_detector() {
  # Silent when off, unlike the watcher's disabled branch, which is loud. Off is
  # this one's ordinary state — every install that has not applied the
  # drift-pubsub module lands here — so a line saying so on every pod start
  # would be noise in the log of an install that is behaving exactly as
  # intended.
  drift_detector_enabled || return 0

  # Said once, up front, in terms of what stops working. The detector's own
  # error for an empty --project names the flag, and the flag's name is not
  # something an operator of this container set: the operator sets
  # spec.harness.projectId, and driftDetectorEnabled() in
  # platformagent_manifests.go only writes DRIFT_DETECTOR_ENABLED=true when that
  # and the other two harness fields are all present. Reaching here with one
  # empty therefore means the enable arrived by some route other than the CR —
  # a hand-edited Deployment during an incident is the realistic one.
  if [ -z "${DRIFT_DETECTOR_PROJECT_ID:-}" ] ||
    [ -z "${DRIFT_DETECTOR_CLUSTER_NAME:-}" ] ||
    [ -z "${DRIFT_DETECTOR_CLUSTER_LOCATION:-}" ]; then
    echo "start-services: ALERT the drift-detector is enabled but its project, cluster name or cluster location is empty, so it will exit on every start — NO out-of-band changes are being detected. Set spec.harness.projectId, .location and .clusterName on the PlatformAgent." >&2
  fi

  # The same token the watcher posts with, and the same failure: the detector
  # refuses to start when the named variable is empty. Warned about separately
  # from the watcher's copy of this check because the two processes are enabled
  # independently — an install running the detector with the watcher switched
  # off would otherwise get no warning at all.
  if [ -z "${SESSION_KV_API_KEY:-}" ]; then
    echo "start-services: ALERT SESSION_KV_API_KEY is empty, so drift-detector cannot authenticate to the Session KV server and will exit on every start — NO out-of-band changes are being detected. Add the key to the agent Secret (upgrade.sh backfills it; the chart and the Terraform composition generate it on a fresh install) and restart the pod." >&2
  fi

  # Built as an array because three of the flags have to be omitted rather than
  # passed empty, which a single backslash-continued command line cannot do.
  local detector_args=(
    --project="${DRIFT_DETECTOR_PROJECT_ID:-}"
    --in-cluster
    --cluster-name="${DRIFT_DETECTOR_CLUSTER_NAME:-}"
    --cluster-location="${DRIFT_DETECTOR_CLUSTER_LOCATION:-}"
    --profiles-dir="${CREDENTIAL_PROXY_WORKSPACE_ROOT:-/opt/data}/profiles"
    # --daemon-url is what turns the inject on: empty means the detector
    # classifies, joins and logs, and escalates nothing. The three below travel
    # together for that reason, and are set here rather than left to the
    # operator because they describe how processes inside this container reach
    # each other, exactly as the watcher's equivalents do.
    --daemon-url="${KV_DAEMON_URL}"
    --token-env=SESSION_KV_API_KEY
    --owner=platform
  )

  # Omitted rather than passed empty. --subscription's own default is the
  # subscription name the drift-pubsub module creates, so passing "" would not
  # fall back to it — it would point the detector at a subscription called the
  # empty string, and the startup check would fail on a name nobody chose.
  if [[ -n "${DRIFT_DETECTOR_SUBSCRIPTION:-}" ]]; then
    detector_args+=(--subscription="${DRIFT_DETECTOR_SUBSCRIPTION}")
  fi

  # --gitops-managers has no default to lose, so this is cosmetic rather than
  # load-bearing: it keeps "not configured" spelled the same way as it is for
  # the subscription, and keeps an empty value out of the process table where
  # it reads like a manager named "".
  if [[ -n "${DRIFT_DETECTOR_GITOPS_MANAGERS:-}" ]]; then
    detector_args+=(--gitops-managers="${DRIFT_DETECTOR_GITOPS_MANAGERS}")
  fi

  # Empty when the PlatformAgent carries no Helm release annotations (a
  # kustomize or hand install); omitted for the reason above.
  if [[ -n "${DRIFT_DETECTOR_OWN_RELEASE:-}" ]]; then
    detector_args+=(--own-release="${DRIFT_DETECTOR_OWN_RELEASE}")
  fi

  # A bare flag rather than a value, so it is appended or omitted rather than
  # passed false. drift_detector_log_dropped above has the cost of leaving it
  # on and the two reasons to turn it on.
  if drift_detector_log_dropped; then
    detector_args+=(--log-dropped)
  fi

  (
    # The same trap as the watcher's supervisor, for the same reason: it is what
    # lets terminate() signal the detector and this subshell together without the
    # loop launching a replacement while the drain is still waiting.
    trap 'exit 0' TERM

    delay="${DRIFT_RETRY_MIN_SECONDS}"
    consecutive=0
    while true; do
      # Inside the subshell, not before it. This is the last launcher, so nothing
      # is waiting behind it to be started — what a foreground wait would delay is
      # the script's arrival at the `wait -n` on the credential path at the bottom
      # of this file. For as long as the deadline ran, a dead credential runtime
      # or Envoy would not end the container, and the restart that is their whole
      # failure contract would not happen.
      #
      # Inside the loop, and not only ahead of it, because the cold start is not
      # the only time the daemon is missing. It runs in the platform-agent
      # container and this one is a native sidecar that outlives it, so an agent
      # restart at any point in the pod's life takes the daemon away while this
      # supervisor keeps going. A wait that ran once would leave every relaunch
      # after that going straight to a connection-refused the detector treats as
      # fatal — the same three short exits and the same "NO out-of-band changes
      # are being detected" as a cold start without the wait, which is the thing
      # the wait exists to stop. Costs nothing when the daemon is up: the first
      # /dev/tcp probe connects and the function returns without sleeping.
      wait_for_drift_daemon

      # After the wait, not before it, so that time spent waiting is not counted
      # as run time. Counting it would let a long wait followed by an immediate
      # failure clear `consecutive` and suppress the ALERT.
      started=$SECONDS
      status=0
      /usr/local/bin/drift-detector "${detector_args[@]}" || status=$?
      ran=$(( SECONDS - started ))

      if [[ "${ran}" -ge "${DRIFT_HEALTHY_RUN_SECONDS}" && "${status}" -ne "${DRIFT_EXIT_NO_PULL}" ]]; then
        delay="${DRIFT_RETRY_MIN_SECONDS}"
        consecutive=0
      else
        consecutive=$(( consecutive + 1 ))
      fi

      echo "start-services: drift-detector exited with status ${status} after ${ran}s (consecutive failed starts: ${consecutive}); retrying in ${delay}s" >&2
      if [[ "${consecutive}" -ge "${DRIFT_SHORT_EXIT_ALERT_COUNT}" ]]; then
        # The same reasoning as the watcher's ALERT above: the container stays
        # Ready either way, so a detector that can never start is otherwise
        # indistinguishable from a fleet where nobody has touched a cluster by
        # hand.
        echo "start-services: ALERT drift-detector has failed to start ${consecutive} times in a row — NO out-of-band changes are being detected" >&2
      fi

      sleep "${delay}"
      delay=$(( delay * 2 ))
      [[ "${delay}" -le "${DRIFT_RETRY_MAX_SECONDS}" ]] || delay="${DRIFT_RETRY_MAX_SECONDS}"
    done
  ) &
  drift_pid=$!
}

# The audit-report store's broker-only listener (#5619,
# agents/platform/scripts/audit_report_store.py), in the api-proxy role only:
# the gateway pod's half, where the agent PVC the store lives on is mounted and
# where the pod's API-audience token (event-watcher-ksa-token) is, which the
# listener reads the cluster JWKS with. Not the platform-agent container: that
# one holds only audience-bound tokens (docs/security-requirements.md).
#
# On only where the operator says so, which it does on every install that
# renders the store (with the A2A stack), and only with exactly `1`: off is the
# state under an operator that predates the store, so it is silent. Supervised
# and restarted in place like the watcher (AUDIT_REPORT_STORE_RETRY_* at the
# top), and like it not on the credential path, so its exit never ends the
# container. It logs to the container's stderr with the other supervised
# processes.

start_audit_report_store() {
  [[ "${AUDIT_REPORT_STORE_ENABLED:-}" == "1" ]] || return 0

  if [ -z "${AUDIT_REPORT_STORE_ALLOWED_SUBJECT:-}" ] || [ -z "${AUDIT_REPORT_STORE_ALLOWED_POD_PREFIX:-}" ]; then
    echo "start-services: ALERT AUDIT_REPORT_STORE_ALLOWED_SUBJECT or AUDIT_REPORT_STORE_ALLOWED_POD_PREFIX is empty, so the audit-report store refuses every request with 403 — profile workers cannot read or write fleet-audit reports. The operator sets both with AUDIT_REPORT_STORE_ENABLED." >&2
  fi

  (
    # The watcher supervisor's trap, for the same reason: see drain_supervised.
    trap 'exit 0' TERM
    delay="${AUDIT_REPORT_STORE_RETRY_MIN_SECONDS}"
    while true; do
      started=$SECONDS
      # See AUDIT_REPORT_STORE_SCRIPT for why it runs as a script.
      "${PROXY_PYTHON}" "${AUDIT_REPORT_STORE_SCRIPT}" || true
      ran=$((SECONDS - started))
      if [[ "${ran}" -ge "${AUDIT_REPORT_STORE_HEALTHY_RUN_SECONDS}" ]]; then
        delay="${AUDIT_REPORT_STORE_RETRY_MIN_SECONDS}"
      fi
      echo "start-services: audit-report store exited after ${ran}s; retrying in ${delay}s" >&2
      sleep "${delay}"
      delay=$((delay * 2))
      [[ "${delay}" -le "${AUDIT_REPORT_STORE_RETRY_MAX_SECONDS}" ]] || delay="${AUDIT_REPORT_STORE_RETRY_MAX_SECONDS}"
    done
  ) &
  store_pid=$!
}

# The findings listener (agents/platform/scripts/findings_listener.py), in the
# api-proxy role only, for the reasons of the audit-report store above: the
# broker's door to the findings routes, the events read (GET /v1/events) and
# the record insert (POST /v1/post-merge/records) of
# Session KV, which runs in the agent container of this pod. On only with FINDINGS_LISTENER_ENABLED exactly `1`.
# The operator does not set it and reserves the name. Supervised and
# restarted in place like the store, and not on the credential path.
#
# It is the one process of this script that does not get the whole
# environment: FINDINGS_KEY_SCRIPT starts it without SESSION_KV_API_KEY and
# with the findings key, which opens the findings routes of Session KV and no
# other route, the events key, which opens GET /v1/events and no other
# route, and the record insert key, which opens POST /v1/post-merge/records
# and no other route. With SESSION_KV_API_KEY empty there is none of the three
# keys: one ALERT, and no listener.
start_findings_listener() {
  [[ "${FINDINGS_LISTENER_ENABLED:-}" == "1" ]] || return 0

  if [ -z "${FINDINGS_LISTENER_ALLOWED_SUBJECT:-}" ] || [ -z "${FINDINGS_LISTENER_ALLOWED_POD_PREFIX:-}" ]; then
    echo "start-services: ALERT FINDINGS_LISTENER_ALLOWED_SUBJECT or FINDINGS_LISTENER_ALLOWED_POD_PREFIX is empty, so the findings listener refuses every request with 403." >&2
  fi

  (
    # The watcher supervisor's trap, for the same reason: see drain_supervised.
    trap 'exit 0' TERM
    delay="${FINDINGS_LISTENER_RETRY_MIN_SECONDS}"
    while true; do
      started=$SECONDS
      status=0
      "${PROXY_PYTHON}" "${FINDINGS_KEY_SCRIPT}" "${PROXY_PYTHON}" "${FINDINGS_LISTENER_SCRIPT}" || status=$?
      if [[ "${status}" -eq "${FINDINGS_KEY_EXIT_NO_KEY}" ]]; then
        echo "start-services: ALERT SESSION_KV_API_KEY is empty, so there is no findings key and the findings listener is not started" >&2
        exit 0
      fi
      ran=$((SECONDS - started))
      if [[ "${ran}" -ge "${FINDINGS_LISTENER_HEALTHY_RUN_SECONDS}" ]]; then
        delay="${FINDINGS_LISTENER_RETRY_MIN_SECONDS}"
      fi
      echo "start-services: findings listener exited after ${ran}s; retrying in ${delay}s" >&2
      sleep "${delay}"
      delay=$((delay * 2))
      [[ "${delay}" -le "${FINDINGS_LISTENER_RETRY_MAX_SECONDS}" ]] || delay="${FINDINGS_LISTENER_RETRY_MAX_SECONDS}"
    done
  ) &
  findings_pid=$!
}

# The session-credential revocation process (`a2a session-revocations`,
# a2a/sessionrevoke), in the broker role only: it subscribes to session turn
# ends on the bus and answers credential_proxy.py's SessionTurnGate on a 0600
# unix socket in this container's runtime directory
# (/var/run/credential-proxy/session-revocations.sock), so a session
# credential stops working when its turn ends. On only where the operator
# arms it, A2A_SESSION_REVOCATIONS=1 beside the session-signing key; without
# the key the broker verifies no session credential and the process has
# nothing to answer. A2A_TASK_REVOCATIONS=1 beside the task-signing key arms
# its task credential ends the same way (-task), with or without the session
# half; with the session half off (-session=false) its session check refuses,
# as no process at all does. Supervised and restarted in place like the
# audit-report store, and not on the credential path: while it is down the
# gates refuse every credential they check, and nothing else stops.
start_session_revocations() {
  local session=false task=false
  if [[ "${A2A_SESSION_REVOCATIONS:-}" == "1" ]]; then
    if [ -z "${A2A_SESSION_SIGNING_PUBLIC_KEYS:-}" ]; then
      echo "start-services: A2A_SESSION_REVOCATIONS=1 but A2A_SESSION_SIGNING_PUBLIC_KEYS is empty; session turn ends are not subscribed" >&2
    else
      session=true
    fi
  fi
  if [[ "${A2A_TASK_REVOCATIONS:-}" == "1" ]]; then
    if [ -z "${A2A_TASK_SIGNING_PUBLIC_KEYS:-}" ]; then
      echo "start-services: A2A_TASK_REVOCATIONS=1 but A2A_TASK_SIGNING_PUBLIC_KEYS is empty; task credential ends are not subscribed" >&2
    else
      task=true
    fi
  fi
  [[ "${session}" == "true" || "${task}" == "true" ]] || return 0
  local refused="session and task credentials are"
  [[ "${task}" == "true" ]] || refused="every session credential is"
  [[ "${session}" == "true" ]] || refused="every task credential is"

  (
    # The watcher supervisor's trap, for the same reason: see drain_supervised.
    trap 'exit 0' TERM
    delay="${SESSION_REVOCATIONS_RETRY_MIN_SECONDS}"
    while true; do
      started=$SECONDS
      /usr/local/bin/a2a session-revocations "-session=${session}" "-task=${task}" || true
      ran=$((SECONDS - started))
      if [[ "${ran}" -ge "${SESSION_REVOCATIONS_HEALTHY_RUN_SECONDS}" ]]; then
        delay="${SESSION_REVOCATIONS_RETRY_MIN_SECONDS}"
      fi
      echo "start-services: ALERT the revocation process exited after ${ran}s; ${refused} refused until it is back; retrying in ${delay}s" >&2
      sleep "${delay}"
      delay=$((delay * 2))
      [[ "${delay}" -le "${SESSION_REVOCATIONS_RETRY_MAX_SECONDS}" ]] || delay="${SESSION_REVOCATIONS_RETRY_MAX_SECONDS}"
    done
  ) &
  revocations_pid=$!
}

write_wif_credentials
# Envoy before the runtime, so the runtime starts knowing Envoy's pid. Envoy
# connects to the runtime's socket per request, so a request in the moment
# before the socket exists is answered 503 and retried, as any other.
if [[ "${CREDENTIAL_PROXY_ROLE}" != "api-proxy" ]]; then
  start_envoy
fi
start_credential_runtime
if [[ "${CREDENTIAL_PROXY_ROLE}" != "broker" && "${CREDENTIAL_PROXY_ROLE}" != "exec" ]]; then
  # The same guard as the watcher, and for the same reason: both post to the
  # Session KV server on this pod's loopback, which the broker and exec pods do
  # not run.
  start_event_watcher
  start_drift_detector
fi
if [[ "${CREDENTIAL_PROXY_ROLE}" == "api-proxy" ]]; then
  start_audit_report_store
  start_findings_listener
fi
if [[ "${CREDENTIAL_PROXY_ROLE}" == "broker" ]]; then
  start_session_revocations
fi

# Only the credential-path services are waited on. The watcher and the drift
# detector are absent from this list deliberately — see the header. envoy_pid is
# empty in the api-proxy role, and `wait -n` rejects an empty argument, so it is
# expanded unquoted. `-p` names the one that exited; its status is the
# container's, once report_credential_path_exit has said whose it was: the
# report is the last command, and it returns the status it was given.
# `-p` unsets its variable when no process was waited for, which a trapped
# SIGTERM is, so the expansion carries a default or `set -u` ends the script
# on this line instead of the report.
exit_status=0
# shellcheck disable=SC2086
wait -n -p ended_pid "${runtime_pid}" ${envoy_pid} || exit_status=$?
report_credential_path_exit "${ended_pid-}" "${exit_status}"
