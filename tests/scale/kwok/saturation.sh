#!/usr/bin/env bash
# tests/scale/kwok/saturation.sh -- what one proxy does under concurrent callers.
#
# Sweeps the k8s-api-proxy's shared in-flight cap against a number of
# concurrent callers on an existing, seeded KWOK cluster (kwok-cluster.sh up
# NAME, then k8s-operator/cmd/kwok-seed). Each (cap, callers) cell starts a
# fresh proxy on loopback, as baseline.sh starts it, with --max-in-flight=CAP,
# runs that many callers for a fixed time, samples the proxy's metrics and
# memory while they run, and records one row: the peak of the slots in use,
# the refusals of the shared cap, the 429s, what the callers counted, the
# proxy's peak memory, and the CPU the proxy and the whole host used.
#
# SATURATION_CALLER picks what a caller is, for the whole sweep.
#
# `generator`, the default: the cell's callers are the workers of one
# k8s-operator/cmd/kwok-load process, which share one HTTP transport and keep
# one connection each. A read costs the machine a round trip, so the rate is
# the proxy's to set, and the row carries the generator's own counts: the 2xx
# rate, the latencies of 2xx, the proxy's refusals as the workers received
# them, the requests still refused after their retries. Down one cap, the
# caller count at which the rate stops rising while the latency and the
# refusals grow is where this one proxy process stopped serving more, on this
# machine and this profile's pages. What still limits that reading: workers
# are a closed loop, the generator speaks HTTP/1.1 where the CLI negotiates
# HTTP/2, the smoke profile's pages are small, and it is one process, not the
# install's two replicas.
#
# `kubectl`: every read is a new CLI process, with its own start-up,
# kubeconfig load and TLS handshake, so on a small machine the request rate
# is set by the callers and the host's CPUs, not by the proxy. Those rows are
# observations at that rate: they do not locate the proxy's saturation point
# and must not be used to size the in-flight cap; the two CPU columns say,
# per cell, which side was the limit. It stays because it is the only caller
# that goes through the real client's retries, and for comparing with
# earlier runs.
#
# SATURATION_UPSTREAM picks what is behind the proxy, for the whole sweep.
#
# `kwok`, the default: the seeded KWOK cluster's API server, which the proxy
# reaches as the `kube-proxy` ServiceAccount. It is a real API server, with
# its storage, its authorization and its priority and fairness, and it runs
# on this machine: where it is busy before the proxy is, the rows show the
# API server's rate and not the proxy's.
#
# `fake`: one k8s-operator/cmd/kwok-fake-upstream process, built and started
# here once and stopped when the script ends, which every cell's proxy is
# given as a static upstream (--upstream-url, plain HTTP on loopback). It
# serves PROFILE's nodes, pods and events counts, and the Secrets of a
# profile under profiles/fake/: each page is generated and
# encoded the first time it is asked for and its bytes are replayed after
# that, in gzip for a request that accepts it, and nothing limits the
# requests it serves at once. A 2xx rate that stops rising then points to
# the proxy, provided the host is not busy, the fake's own CPU column is low
# and `errors and non-2xx` is 0. No cluster is needed or touched: NAME only
# labels the record and the files, and the proxy's ServiceAccount, its token
# and its RBAC are not made. What such a sweep does not show: the pages are
# the generator's objects, not what a cluster stores and returns; nothing is
# authenticated or authorized upstream, so no credentials, token refresh or
# RBAC; and the proxy reaches the fake over plain HTTP/1.1 through its
# static transport, so its upstream TLS is not exercised. Its rows are not
# to be compared with a `kwok` sweep's: the pages, the upstream's cost and
# the proxy's path to its upstream all differ. Each row of such a sweep
# carries the fake's CPU over the cell and its peak memory since it started,
# the generator's CPU, and the bytes a 2xx answer put on the wire, so the
# table says which of the proxy, the fake and the generator used the
# machine. No sweep has run the CLI against the fake, so `fake` with the
# `kubectl` caller is refused, and the reads this script makes itself (the
# warm-up of each proxy, the calibration) are single `curl` requests through
# the proxy instead of CLI reads. A profile with pod_payload_bytes is served
# with its Pods padded as the seeder pads them, with text gzip keeps most of:
# `smoke-heavy` behind the fake is the sweep's memory axis, a pods page of
# about 27 MiB of JSON, 18 MiB or more in gzip, that no entry of the proxy's
# response cache can hold, and the README says how to read its rows.
#
# SATURATION_READS picks the reads a caller makes, in order. `secrets` is one
# page of Secrets, the read the proxy buffers whole to redact, and is taken
# behind the fake upstream only, on a profile that sets `secrets`
# (profiles/fake/smoke-secrets.json): the seeder creates no Secrets. It is
# refused where KUBE_PROXY_REDACT_SECRETS is set to a value the proxy reads
# as off, since the proxy started here would inherit it and buffer nothing.
#
# A caller's read is one request for one 500-object page of pods, then of
# events, then of nodes, over and over, with the body discarded: `kubectl get
# --raw` to /dev/null, or a worker's GET. That is the unit the cap was sized
# in. It is not baseline.sh's mix: that one times whole `kubectl get -o json`
# commands, which page, decode and hold a list, and its numbers do not
# compare with these.
#
# Before the first cell each read is made once, timed, through a proxy
# started for that alone and stopped after it, so no cell's proxy has served
# anything but its own warm-up read when its callers start.
# A read that fails, or is still running when a cell would have ended, stops
# the sweep there with the reason: on a cluster that large every row would
# read "0 runs", and the sweep is meant for the smoke-sized cluster.
#
# The result is one JSON record and one Markdown table under
# SATURATION_OUT_DIR, next to each cell's proxy log; the table also goes to
# stdout and to the job summary. Each cell's row is appended to a rows file
# there as the cell ends, and the record is built from that file: a sweep
# that stops before its last cell (a signal, a cell that could not be
# measured) still writes the record and the table from the rows it has, both
# saying it was interrupted and which row is the last, and one that is killed
# outright leaves the rows file itself. It measures and never grades: the run fails
# only when a measurement could not be taken (the proxy did not build or did
# not become healthy, the fake upstream did not build or did not start
# serving, a calibration read did not finish, its metrics could
# not be read or lack a family this script names, the memory limit was
# demanded and could not be applied, the generator refused its command line
# or could not start). A proxy killed at its memory limit is a result: its
# row says so and the sweep goes on. So is a generator cell in which no
# request was answered 2xx.
#
# Usage:
#   tests/scale/kwok/saturation.sh NAME PROFILE
#
#   NAME     the kwok cluster; kwok-cluster.sh kubeconfig NAME must resolve
#            (with SATURATION_UPSTREAM=fake: a label for the record and the files)
#   PROFILE  a name under profiles/ (smoke, smoke-heavy, large-cluster) or the path of a profile JSON;
#            it names the record and picks the default sweep
#
# Environment:
#   SATURATION_SWEEP                    small or full; default: small for the smoke profile, full otherwise
#   SATURATION_CAPS                     space-separated --max-in-flight values; default: the sweep's
#   SATURATION_CALLERS                  space-separated caller counts; default: the sweep's
#   SATURATION_CALLER                   generator or kubectl; default: generator (above)
#   SATURATION_UPSTREAM                 kwok or fake; default: kwok (above)
#   SATURATION_READS                    space-separated reads of pods, events, nodes and secrets, made
#                                       in that order; default: pods events nodes (above)
#   SATURATION_CELL_SECONDS             default: 30; how long callers start new reads in one cell
#   SATURATION_GRACE_SECONDS            default: 15; how long a kubectl read in flight at the cell's end
#                                       may finish, and how long past the cell the generator may take
#                                       to end by itself
#   SATURATION_DISTINCT_REQUESTS        default: 1; each caller's reads carry a field selector of its own
#                                       that excludes nothing, so the proxy cannot answer two callers
#                                       from one upstream fetch; 0 sends every caller the same request
#   SATURATION_MEMORY_LIMIT_MODE        auto, cgroup or none; default: auto (cgroup when it can be applied)
#   SATURATION_MEMORY_LIMIT_BYTES       default: 1073741824, the install's limit for the proxy
#   SATURATION_HOST_MEMORY_FLOOR_BYTES  default: 2147483648; a cell stops its callers when the host's
#                                       MemAvailable falls under it
#   SATURATION_OUT_DIR                  default: tests/scale/kwok/results (gitignored)
#   SATURATION_BIN_DIR                  default: $BASELINE_BIN_DIR, else $KWOK_STATE_DIR/bin
#   SATURATION_SKIP_BUILD               set to anything to reuse the binaries in SATURATION_BIN_DIR
#   SATURATION_PROXY_PORT               default: 18443
#   SATURATION_PROXY_METRICS_PORT       default: 18444
#   SATURATION_FAKE_UPSTREAM_PORT       default: 18445; where the fake upstream listens, on loopback
#   KWOK_WORKDIR, KWOK_STATE_DIR, KWOK_TOOLS_DIR   as in kwok-cluster.sh
set -euo pipefail

readonly SCHEMA_VERSION=1
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
REPO_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
readonly REPO_ROOT
readonly CLUSTER_SCRIPT="$SCRIPT_DIR/kwok-cluster.sh"
readonly PROFILES_DIR="$SCRIPT_DIR/profiles"
readonly PROXY_MODULE_DIR="$REPO_ROOT/k8s-api-proxy"
readonly PROXY_PACKAGE="./cmd/k8s-api-proxy/"
readonly PROXY_BINARY="k8s-api-proxy"
# The load generator, built from the operator's module as the proxy is from
# its own, and only for a sweep whose caller it is.
readonly GENERATOR_MODULE_DIR="$REPO_ROOT/k8s-operator"
readonly GENERATOR_PACKAGE="./cmd/kwok-load/"
readonly GENERATOR_BINARY="kwok-load"
# The fake upstream, built from the same module, and only for a sweep that
# puts it behind the proxy.
readonly FAKE_UPSTREAM_MODULE_DIR="$GENERATOR_MODULE_DIR"
readonly FAKE_UPSTREAM_PACKAGE="./cmd/kwok-fake-upstream/"
readonly FAKE_UPSTREAM_BINARY="kwok-fake-upstream"
readonly KWOK_WORKDIR="${KWOK_WORKDIR:-$HOME/.kwok}"
readonly KWOK_STATE_DIR="${KWOK_STATE_DIR:-$KWOK_WORKDIR/kube-agents}"
readonly KWOK_TOOLS_DIR="${KWOK_TOOLS_DIR:-$KWOK_STATE_DIR/bin}"
readonly SATURATION_OUT_DIR="${SATURATION_OUT_DIR:-$SCRIPT_DIR/results}"
readonly DEFAULT_BIN_DIR="${BASELINE_BIN_DIR:-$KWOK_STATE_DIR/bin}"
readonly SATURATION_BIN_DIR="${SATURATION_BIN_DIR:-$DEFAULT_BIN_DIR}"
readonly SATURATION_SKIP_BUILD="${SATURATION_SKIP_BUILD:-}"
readonly SATURATION_PROXY_PORT="${SATURATION_PROXY_PORT:-18443}"
readonly SATURATION_PROXY_METRICS_PORT="${SATURATION_PROXY_METRICS_PORT:-18444}"
readonly SATURATION_FAKE_UPSTREAM_PORT="${SATURATION_FAKE_UPSTREAM_PORT:-18445}"
readonly RECORD_PREFIX="saturation"
# A record or table still being written; moved to its name when complete.
readonly PARTIAL_SUFFIX=".partial"
# One JSON line per finished cell, appended as the cell ends. It is what the
# record's rows are read from, and it is removed once a record holds them.
readonly ROWS_FILE_SUFFIX="-rows.jsonl"
# The rows file as jq reads it, from its text: $lines is every line that is
# not empty, $rows the ones that are a JSON object. A line that is neither, a
# row cut short by a kill or a full disk, is left out and counted, so one bad
# line does not cost the record the rows before it.
# shellcheck disable=SC2016 # the variables are jq's
readonly ROWS_PARSE_JQ='[split("\n")[] | select(length > 0)] as $lines | [$lines[] | fromjson? | select(type == "object")] as $rows'
# Why a record says it is incomplete when the sweep itself ran every cell.
readonly REASON_ROWS_UNREADABLE="the sweep ran every cell, but the rows file does not hold a readable row for each"
# What the script exits with when a signal ends it: 128 plus the signal's
# number, as a shell reports a process a signal killed.
readonly SIGINT_EXIT=130
readonly SIGTERM_EXIT=143
readonly SIGNAL_INT="SIGINT"
readonly SIGNAL_TERM="SIGTERM"

# The sweeps. The proxy's own default cap (defaultMaxInFlight in
# k8s-api-proxy/pkg/proxyserver/server.go) leads both, so every run has the
# shipped configuration as its first rows. The small sweep is what a pull
# request can afford: four cells, with callers under the default cap, over it,
# and at the higher cap. The full one is the measurement.
readonly DEFAULT_MAX_IN_FLIGHT=24
readonly SWEEP_SMALL="small"
readonly SWEEP_FULL="full"
readonly SMALL_SWEEP_PROFILE="smoke"
readonly SMALL_CAPS="$DEFAULT_MAX_IN_FLIGHT 64"
readonly SMALL_CALLERS="16 64"
readonly FULL_CAPS="$DEFAULT_MAX_IN_FLIGHT 32 48 64 96"
readonly FULL_CALLERS="8 16 32 64 128 250"
readonly SATURATION_SWEEP="${SATURATION_SWEEP:-}"
readonly SATURATION_CAPS="${SATURATION_CAPS:-}"
readonly SATURATION_CALLERS="${SATURATION_CALLERS:-}"
# What a caller is. The generator is the default because only its rows can
# locate where the proxy stops serving more: N CLI processes spend the
# machine on themselves. The CLI stays selectable: it alone goes through the
# real client's retries, and earlier runs were made with it.
readonly CALLER_KUBECTL="kubectl"
readonly CALLER_GENERATOR="generator"
readonly SATURATION_CALLER="${SATURATION_CALLER:-$CALLER_GENERATOR}"
# What is behind the proxy. The KWOK cluster is the default: a run by hand
# with nothing set sweeps against a real API server, and its record and table
# are what they were before there was a choice. The workflow sets this for
# each of its two legs. The fake replays encoded pages and limits nothing,
# for a sweep that is to load the proxy and not an API server.
readonly UPSTREAM_KWOK="kwok"
readonly UPSTREAM_FAKE="fake"
readonly SATURATION_UPSTREAM="${SATURATION_UPSTREAM:-$UPSTREAM_KWOK}"
# A cell is short because a sweep is many cells. It must still outlast the
# CLI's retries of a 429 (ten, one second apart) or no read could fail on them
# inside a cell.
readonly SATURATION_CELL_SECONDS="${SATURATION_CELL_SECONDS:-30}"
# A read in flight when the cell ends gets this long to finish and be counted;
# after it the read is ended and counted as cut off, not as a failure.
readonly SATURATION_GRACE_SECONDS="${SATURATION_GRACE_SECONDS:-15}"
# What one cell usually costs beyond its callers' time, for the estimate
# printed before the sweep: the proxy's start, the warm-up read, the stop, the
# record. An estimate, not a bound: a proxy slow to answer its health path, a
# cell stopped the hard way and a proxy slow to stop each have a longer wait.
readonly CELL_OVERHEAD_SECONDS=10
readonly POSITIVE_INT_PATTERN='^[1-9][0-9]*$'
# An exit code as a caller's subshell wrote it down.
readonly EXIT_CODE_PATTERN='^[0-9]+$'

# The memory limit. `cgroup` puts each cell's proxy alone in a cgroup v2 group
# with memory.max at the limit and no swap, and sets GOMEMLIMIT to the share
# of the limit the operator sets (kubeProxyGoMemLimitPercent of
# kubeProxyMemoryLimit in k8s-operator/internal/controller/kube_proxy_manifests.go).
# `none` applies neither and only reports the peaks beside the limit. `auto`
# is cgroup where a group can be made and none, with the reason printed,
# where it cannot.
readonly MODE_AUTO="auto"
readonly MODE_CGROUP="cgroup"
readonly MODE_NONE="none"
readonly SATURATION_MEMORY_LIMIT_MODE="${SATURATION_MEMORY_LIMIT_MODE:-$MODE_AUTO}"
readonly PROXY_MEMORY_LIMIT_BYTES=1073741824
readonly SATURATION_MEMORY_LIMIT_BYTES="${SATURATION_MEMORY_LIMIT_BYTES:-$PROXY_MEMORY_LIMIT_BYTES}"
readonly GOMEMLIMIT_PERCENT=85
readonly PERCENT_DIVISOR=100
readonly CGROUP_ROOT="/sys/fs/cgroup"
readonly CGROUP_PREFIX="kube-agents-saturation"
readonly CGROUP_CONTROLLERS_FILE="cgroup.controllers"
readonly CGROUP_SUBTREE_FILE="cgroup.subtree_control"
readonly CGROUP_PROCS_FILE="cgroup.procs"
readonly CGROUP_MEMORY_MAX_FILE="memory.max"
readonly CGROUP_SWAP_MAX_FILE="memory.swap.max"
readonly CGROUP_EVENTS_FILE="memory.events"
readonly CGROUP_PEAK_FILE="memory.peak"
readonly CGROUP_OOM_KILL_EVENT="oom_kill"
# CPU. The proxy's is the CPU time it used over a cell: from its group's
# cpu.stat (usage_usec, every process the group ever held, still readable
# after the proxy died) where it runs in one, else utime + stime of
# /proc/<pid>/stat, in clock ticks. The host's is the share of all CPU time
# over the same window that was not idle or waiting on I/O, from the first
# line of /proc/stat.
readonly CGROUP_CPU_STAT_FILE="cpu.stat"
readonly CGROUP_CPU_USAGE_KEY="usage_usec"
readonly CPU_SOURCE_CGROUP="cgroup cpu.stat usage_usec"
readonly CPU_SOURCE_PROC="/proc/<pid>/stat utime+stime"
# utime and stime are fields 14 and 15 of /proc/<pid>/stat; counted here from
# after the command name, which may itself hold spaces and is cut away first.
readonly PID_STAT_AFTER_COMM='s/^.*) //'
readonly PID_STAT_UTIME_FIELD=12
readonly PID_STAT_STIME_FIELD=13
# Ticks per second of those two fields: asked of getconf, and Linux's USER_HZ
# where getconf is missing.
readonly CLOCK_TICK_CONF="CLK_TCK"
readonly DEFAULT_CLOCK_TICKS=100
readonly USEC_PER_SECOND=1000000
readonly HOST_STAT_FILE="/proc/stat"
readonly HOST_STAT_CPU_KEY="cpu"
# Columns of that line: user nice system idle iowait irq softirq steal are 2
# to 9 (guest time is already inside user and nice).
readonly HOST_STAT_FIRST_FIELD=2
readonly HOST_STAT_LAST_FIELD=9
readonly HOST_STAT_IDLE_FIELD=5
readonly HOST_STAT_IOWAIT_FIELD=6
readonly CGROUP_NO_SWAP=0
readonly CGROUP_REMOVE_ATTEMPTS=10
# Run as root through `sudo -n sh -c`: the cgroup files are root's, and a
# redirect written in this script would be opened by this shell, not by sudo.
# shellcheck disable=SC2016 # the positional parameters are for the root shell, not this one
readonly ROOT_WRITE_SCRIPT='printf "%s\n" "$1" >"$2"'
# What the proxy's launching subshell exits with when it cannot enter its
# group, so that is told apart from the proxy failing to start.
readonly CGROUP_JOIN_FAILED_EXIT=97
# Callers are local processes: hundreds of CLI ones, each small since a raw
# read goes straight to /dev/null, or the one generator, which discards
# bodies as they arrive. Should the machine run out of memory anyway, the
# kernel should take a caller, not the kwok API server or the runner; for the
# generator that costs the cell its caller's counts, and the row says so.
# 1000 is the highest badness adjustment, and raising one's own needs no
# privilege. The MemAvailable floor below is the same safety net one step
# earlier.
readonly CALLER_OOM_SCORE_ADJ=1000
readonly OOM_SCORE_ADJ_FILE="/proc/self/oom_score_adj"
readonly SATURATION_HOST_MEMORY_FLOOR_BYTES="${SATURATION_HOST_MEMORY_FLOOR_BYTES:-2147483648}"
readonly MEMINFO_FILE="/proc/meminfo"
readonly MEMINFO_AVAILABLE_KEY="MemAvailable:"
readonly MEMINFO_TOTAL_KEY="MemTotal:"

readonly LOOPBACK="127.0.0.1"
# The fake upstream. Its one line on stdout, once it is serving, is this
# prefix and its URL (servingPrefix and servingScheme in
# k8s-operator/cmd/kwok-fake-upstream/main.go; the wiring test reads both
# sides). The proxy is handed the URL as its static upstream, by the flag
# server.go names upstreamURLFlag.
readonly FAKE_UPSTREAM_SERVING_PREFIX="serving "
readonly FAKE_UPSTREAM_SCHEME="http://"
readonly FAKE_UPSTREAM_URL="$FAKE_UPSTREAM_SCHEME$LOOPBACK:$SATURATION_FAKE_UPSTREAM_PORT"
readonly PROXY_UPSTREAM_URL_FLAG="upstream-url"
# The idle connections the proxy's static transport keeps to its upstream
# (staticMaxIdleConnsPerHost in k8s-api-proxy/pkg/upstream/static.go; the
# wiring test reads both sides). The table's note names it.
readonly PROXY_STATIC_IDLE_CONNECTIONS=32
readonly FAKE_UPSTREAM_LOG_SUFFIX="-fake-upstream.log"
# How many times its log is looked at for that line, a second apart. It opens
# a port and prints; half a minute is a process that will not.
readonly FAKE_UPSTREAM_START_PROBES=30
# How long the exit trap gives it between SIGTERM and SIGKILL, on top of the
# proxy's: it ends at once on SIGTERM and holds nothing to flush.
readonly FAKE_UPSTREAM_STOP_TIMEOUT_SECONDS=2
# One read this script makes itself through a proxy with the fake behind it,
# in place of a CLI read: a loopback request for a page that is generated in
# well under a second.
readonly FAKE_READ_TIMEOUT_SECONDS=10
# What a calibration read through such a proxy hands curl as a header: the
# name alone, which makes curl send no Accept where it would send `*/*`. The
# generator sends none, and the fake keeps a page per Accept header, so the
# calibration's page is then the one the callers read and not a second copy.
readonly FAKE_CALIBRATION_ACCEPT_HEADER="Accept:"
# The warm-up read of such a proxy: one object, so the proxy has forwarded a
# request and holds next to nothing for it when its idle memory is read.
readonly FAKE_WARMUP_PATH="/api/v1/nodes?limit=1"
# The proxy's identity and its caller, as baseline.sh sets them up; its
# comments say why each is what it is. tests/test_scale_lane_wiring.py holds
# the two scripts to the same values.
readonly RBAC_NAMESPACE="default"
readonly PROXY_SA="kube-proxy"
readonly CALLER_NAME="scale-caller"
readonly PROXY_AUTH_MODE="none"
readonly CALLER_PLACEHOLDER_TOKEN="unused-under-auth-mode-none"
readonly PROXY_VIEW_BINDING="kube-proxy-view"
readonly PROXY_NODES_ROLE="kube-proxy-nodes-read"
readonly PROXY_NODES_BINDING="kube-proxy-nodes-read"
readonly PROXY_NODES_VERBS="get,list,watch"
readonly PROXY_NODES_RESOURCE="nodes"
readonly VIEW_CLUSTERROLE="view"
readonly PROXY_CLUSTER_ID="in-cluster"
# What the proxy's routes to a cluster start with, before the cluster's id:
# the caller kubeconfig's server and the generator's base URL both carry it.
readonly PROXY_CLUSTER_ROUTE_PREFIX="/clusters/"
# The token must outlive the sweep; the estimate is checked against it.
readonly TOKEN_DURATION_SECONDS=7200
readonly PROXY_CERT_SUBJECT="/CN=kube-proxy-local"
readonly PROXY_CERT_SAN="subjectAltName=IP:127.0.0.1,DNS:localhost"
readonly PROXY_CERT_CURVE="prime256v1"
readonly PROXY_CERT_DAYS=2
readonly PROXY_CONTEXT="proxy"
readonly PROXY_HEALTHZ_PATH="/_kube_proxy/healthz"
readonly PROXY_START_TIMEOUT_SECONDS=60
# One probe of the health path. Without it a proxy that accepts the connection
# and never answers holds the script, and the exit trap behind it.
readonly HEALTH_PROBE_TIMEOUT_SECONDS=5
readonly PROXY_MAX_IN_FLIGHT_FLAG="max-in-flight"
readonly PROXY_LOG_TAIL_LINES=20
readonly METRICS_PATH="/metrics"
# Copied from k8s-api-proxy/pkg/k8sapiproxy/metrics.go; the wiring test reads
# both sides.
readonly PROXY_REQUESTS_METRIC="kubeagents_kube_proxy_requests_total"
readonly PROXY_SLOTS_IN_USE_METRIC="kubeagents_kube_proxy_in_flight_slots_in_use"
readonly PROXY_SLOTS_CAPACITY_METRIC="kubeagents_kube_proxy_in_flight_slots_capacity"
readonly PROXY_SLOTS_REFUSED_METRIC="kubeagents_kube_proxy_in_flight_slots_refused_total"
readonly PROXY_OUTCOME_LABEL="outcome"
readonly PROXY_OUTCOME_THROTTLED="throttled"
# What the CLI prints when a read is still answered 429 after its retries: the
# Status reason, or client-go's own wording when the body is not a Status. The
# proxy's message (throttledMessage in handler.go) matches the second form too.
readonly THROTTLED_STDERR_PATTERN='TooManyRequests|too many requests'
readonly SCRAPE_TIMEOUT_SECONDS=5
readonly FINAL_SCRAPE_ATTEMPTS=5
# The reads: by default one page of each collection baseline.sh lists, or
# the ones SATURATION_READS names among READ_PATHS, at the page size
# the CLI and the fleet collectors read at. One `kubectl get --raw` is one
# request, which client-go retries on a 429 with Retry-After as it does any
# other (rest.Request.Stream), and whose path keeps the kubeconfig server's
# /clusters/<id> prefix (rest.Request.RequestURI).
readonly PAGE_LIMIT=500
readonly DEFAULT_READ_NAMES="pods events nodes"
readonly READ_NAMES="${SATURATION_READS:-$DEFAULT_READ_NAMES}"
declare -A READ_PATHS=(
  [pods]="/api/v1/pods"
  [events]="/api/v1/events"
  [nodes]="/api/v1/nodes"
  [secrets]="/api/v1/secrets"
)
readonly READ_PATHS
# The one read only the fake upstream serves at a profile's size, and the
# profile key that says how many objects it has.
readonly FAKE_ONLY_READ="secrets"
# READ_NAMES whole: names and the spaces between them, so no newline, tab or
# glob character reaches the split.
readonly READ_NAMES_PATTERN='^[a-z ]+$'
# The proxy's switch for Secret redaction (redactSecretsEnv in
# k8s-api-proxy/pkg/proxyserver/server.go), which the proxy started here
# inherits, and the values its envBoolOrDefault reads as off, compared
# lowercased as it compares them. Redaction is on unless one is set.
readonly PROXY_REDACT_ENV="KUBE_PROXY_REDACT_SECRETS"
readonly PROXY_REDACT_OFF_PATTERN='^[[:space:]]*(0|false|no)[[:space:]]*$'
# Identical concurrent reads are coalesced by the proxy into one upstream
# fetch, which would let N callers hold N slots over one body. A field
# selector that names an object no cluster has (metadata.name != this) keeps
# every object in the page and makes each caller's request its own.
readonly SATURATION_DISTINCT_REQUESTS="${SATURATION_DISTINCT_REQUESTS:-1}"
readonly DISTINCT_SELECTOR_PREFIX="fieldSelector=metadata.name%21%3Dsaturation-caller-"
readonly CALIBRATION_CALLER_INDEX=0
readonly CALIBRATION_LABEL="calibration"
readonly WARMUP_ARGS="get namespaces -o name"
# How one CLI invocation ended, as a caller writes it down.
readonly CLASS_OK="ok"
readonly CLASS_THROTTLED="throttled_after_retries"
readonly CLASS_FAILED="failed"
readonly CLASS_CUT_OFF="cut_off"
# What `timeout` exits with when the read outlived its deadline: 124, or 137
# when it had to follow SIGTERM with SIGKILL.
readonly TIMEOUT_EXIT=124
readonly TIMEOUT_KILLED_EXIT=137
# After a read's deadline `timeout` sends SIGTERM, and SIGKILL this much later.
readonly CALLER_KILL_AFTER_SECONDS=5
# A caller still running this long after its last read's own deadline is stuck.
readonly CALLER_REAP_MARGIN_SECONDS=20
# The generator's exit codes, copied from k8s-operator/cmd/kwok-load/main.go
# (exitFailure, exitUsage; the wiring test reads both sides). 1 with a result
# printed is a run in which no request was answered 2xx, which is a row; 1
# without one is a run that could not start, and 2 a command line it refused,
# which are faults of this script or this machine.
readonly GENERATOR_FAILURE_EXIT=1
readonly GENERATOR_USAGE_EXIT=2
# What a generator cell leaves in its directory: the generator's stdout, which
# is its one JSON object and nothing else, and its exit code as `timeout`
# passed it on.
# The command a generator runs under, by the name it has in the process
# table: read_generator_cpu finds the generator as its child.
readonly TIMEOUT_COMMAND="timeout"
readonly GENERATOR_RESULT_NAME="generator.json"
readonly GENERATOR_EXIT_NAME="generator.exit"
# That stdout as jq reads it, slurped: the one object, or null for anything
# else (nothing, two values, a value that is not an object).
readonly GENERATOR_RESULT_JQ='if length == 1 and (.[0] | type) == "object" then .[0] else null end'
readonly STOP_FILE_NAME="stop"
readonly SAMPLE_INTERVAL_SECONDS="0.5"
readonly POLL_SECONDS=1
readonly STOP_TIMEOUT_SECONDS=30
# How long the exit trap gives the proxy between SIGTERM and SIGKILL. Shorter
# than a cell's: nothing is measured after this point, and a cancelled job has
# about ten seconds before the runner kills what is left.
readonly EXIT_STOP_TIMEOUT_SECONDS=5
readonly STDERR_KEEP_BYTES=300
readonly SECONDS_PER_MINUTE=60
readonly KIB=1024
readonly MIB=1048576
readonly OUTCOME_OK="ok"
# The column that divides the proxy's RSS growth over a cell by the slots in
# use at their peak. Named for what it is: an observation on this profile's
# pages, not what a slot costs.
readonly RSS_GROWTH_COLUMN="RSS growth MiB per slot used"
export KWOK_WORKDIR KWOK_STATE_DIR KWOK_TOOLS_DIR
export PATH="$KWOK_TOOLS_DIR:$PATH"

usage() { sed -n '2,/^[^#]/p' "${BASH_SOURCE[0]}" | sed '$d' | sed 's/^# \{0,1\}//'; }
log() { echo "==> $*"; }
warn() { echo "WARNING: $*" >&2; }
die() { echo "ERROR: $*" >&2; exit 1; }
need() {
  local tool
  for tool in "$@"; do command -v "$tool" >/dev/null 2>&1 || die "$tool is not on PATH"; done
}
now_iso() { date -u +%Y-%m-%dT%H:%M:%SZ; }
now_seconds() { date +%s; }
now_float() { date +%s.%N; }
elapsed() { awk -v a="$1" -v b="$2" 'BEGIN { printf "%.3f", b - a }'; }
kc_admin() { kubectl --kubeconfig "$KC" --context "$CTX" "$@"; }

# proc_mem PID FIELD: VmHWM or VmRSS of a live process in bytes, null once it is gone.
proc_mem() {
  local kb=""
  if [ -r "/proc/$1/status" ]; then
    kb="$(awk -v key="$2:" '$1 == key { print $2 }' "/proc/$1/status" 2>/dev/null || true)"
  fi
  if [ -n "$kb" ]; then echo $(( kb * KIB )); else echo null; fi
}

# meminfo_bytes KEY: one field of /proc/meminfo in bytes, empty when it cannot be read.
meminfo_bytes() {
  if [ -r "$MEMINFO_FILE" ]; then
    awk -v key="$1" -v kib="$KIB" '$1 == key { printf "%d", $2 * kib; exit }' "$MEMINFO_FILE" 2>/dev/null || true
  fi
}

# host_cpu_ticks: "<total> <idle>" from /proc/stat, every CPU summed, idle
# with iowait; empty when it cannot be read.
host_cpu_ticks() {
  if [ -r "$HOST_STAT_FILE" ]; then
    awk -v key="$HOST_STAT_CPU_KEY" -v first="$HOST_STAT_FIRST_FIELD" -v last="$HOST_STAT_LAST_FIELD" \
      -v idle="$HOST_STAT_IDLE_FIELD" -v iowait="$HOST_STAT_IOWAIT_FIELD" '
      $1 == key { total = 0; for (i = first; i <= last; i++) total += $i; printf "%d %d", total, $idle + $iowait; exit }' \
      "$HOST_STAT_FILE" 2>/dev/null || true
  fi
}

# host_busy_percent "TOTAL IDLE" "TOTAL IDLE": the share of CPU time between
# two host_cpu_ticks readings that was not idle, one decimal; null without both.
host_busy_percent() {
  if [ -z "$1" ] || [ -z "$2" ]; then echo null; return 0; fi
  awk -v before="$1" -v after="$2" 'BEGIN {
    split(before, b, " "); split(after, a, " ")
    if (a[1] <= b[1]) { print "null"; exit }
    printf "%.1f", (1 - (a[2] - b[2]) / (a[1] - b[1])) * 100
  }'
}

# proxy_cpu_usec: the CPU time the proxy has used so far, in microseconds,
# from the source PROXY_CPU_SOURCE names; empty when it cannot be read (a
# proxy that is gone, outside a group).
PROXY_CPU_SOURCE=""
CLOCK_TICKS=""
# pid_cpu_usec PID: the CPU time a live process has used, utime + stime of
# /proc/<pid>/stat in microseconds; empty for no PID or a process that is
# gone. The proxy outside a group and the fake upstream are both read here.
pid_cpu_usec() {
  if [ -n "$1" ] && [ -r "/proc/$1/stat" ]; then
    { sed "$PID_STAT_AFTER_COMM" "/proc/$1/stat" 2>/dev/null || true; } \
      | awk -v utime="$PID_STAT_UTIME_FIELD" -v stime="$PID_STAT_STIME_FIELD" -v ticks="$CLOCK_TICKS" -v usec="$USEC_PER_SECOND" \
        'NF >= stime { printf "%d", ($utime + $stime) * usec / ticks }'
  fi
}
proxy_cpu_usec() {
  if [ "$PROXY_CPU_SOURCE" = "$CPU_SOURCE_CGROUP" ]; then
    awk -v key="$CGROUP_CPU_USAGE_KEY" '$1 == key { printf "%d", $2; exit }' "$CELL_CGROUP/$CGROUP_CPU_STAT_FILE" 2>/dev/null || true
  else
    pid_cpu_usec "$PROXY_PID"
  fi
}

# read_proxy_cpu: keep the latest reading and when it was taken, so a proxy
# that dies outside a group still has its last one.
LAST_PROXY_CPU_USEC=""
LAST_PROXY_CPU_AT=""
read_proxy_cpu() {
  local usec
  usec="$(proxy_cpu_usec)"
  if [ -n "$usec" ]; then
    LAST_PROXY_CPU_USEC="$usec"
    LAST_PROXY_CPU_AT="$(now_float)"
  fi
}

# scrape FILE: the proxy's metrics into FILE; non-zero when the listener does not answer.
scrape() {
  curl -fsS --max-time "$SCRAPE_TIMEOUT_SECONDS" -o "$1" \
    "http://$LOOPBACK:$SATURATION_PROXY_METRICS_PORT$METRICS_PATH" 2>/dev/null
}

# metric_value FILE NAME: the value of a series without labels as an integer, empty when absent.
metric_value() {
  awk -v name="$2" '$1 == name { printf "%d", $2; exit }' "$1"
}

# requests_by_outcome FILE: the proxy's requests_total summed over every other
# label, as a JSON object keyed by outcome; {} when the family has no series.
requests_by_outcome() {
  awk -v prefix="$PROXY_REQUESTS_METRIC{" -v key="$PROXY_OUTCOME_LABEL=\"" '
    index($0, prefix) == 1 {
      at = index($0, key)
      if (at == 0) next
      rest = substr($0, at + length(key))
      outcome = substr(rest, 1, index(rest, "\"") - 1)
      sum[outcome] += $NF
    }
    END { for (outcome in sum) printf "%s\t%d\n", outcome, sum[outcome] }' "$1" \
    | jq -R -s 'split("\n") | map(select(length > 0) | split("\t") | {key: .[0], value: (.[1] | tonumber)}) | from_entries'
}

# stop_process PID [GRACE_SECONDS]: SIGTERM, wait up to GRACE_SECONDS
# (STOP_TIMEOUT_SECONDS when not given), then SIGKILL, so a process that
# ignores SIGTERM cannot hold the script. Sets STOPPED_EXIT; it must run in
# this shell, since only the parent can wait.
# tests/test_scale_lane_wiring.py reads this function and times its loop for
# every call, so it keeps the form it has: the locals on one line, a loop
# counted by the grace that only tests the process and sleeps, the SIGKILL on
# the line after it. A call passes the proxy's pid or the fake upstream's
# and, at most, a constant.
# The test holds a call by where it is: one in cleanup, or in a function
# cleanup reaches, may wait no longer than the exit trap can afford.
STOPPED_EXIT=""
stop_process() {
  local pid="$1" grace="${2:-$STOP_TIMEOUT_SECONDS}"
  if kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 "$grace"); do
      kill -0 "$pid" 2>/dev/null || break
      sleep "$POLL_SECONDS"
    done
    if kill -0 "$pid" 2>/dev/null; then kill -KILL "$pid" 2>/dev/null || true; fi
  fi
  set +e
  wait "$pid"
  STOPPED_EXIT=$?
  set -e
}

# ─── The memory limit ────────────────────────────────────────────────────────
root_write() { sudo -n sh -c "$ROOT_WRITE_SCRIPT" sh "$1" "$2"; }

# cgroup_probe: whether this machine lets the script make a memory-limited
# group. Sets CGROUP_UNAVAILABLE_REASON when it does not.
CGROUP_UNAVAILABLE_REASON=""
cgroup_probe() {
  local probe="$CGROUP_ROOT/$CGROUP_PREFIX-$$-probe" err="$TMP_DIR/cgroup-probe.err"
  if [ ! -f "$CGROUP_ROOT/$CGROUP_CONTROLLERS_FILE" ]; then
    CGROUP_UNAVAILABLE_REASON="$CGROUP_ROOT is not a cgroup v2 mount (no $CGROUP_CONTROLLERS_FILE)"
    return 1
  fi
  if ! command -v sudo >/dev/null 2>&1; then
    CGROUP_UNAVAILABLE_REASON="sudo is not on PATH, and only root may make a group under $CGROUP_ROOT"
    return 1
  fi
  if ! sudo -n true 2>"$err"; then
    CGROUP_UNAVAILABLE_REASON="sudo -n is refused ($(head -c "$STDERR_KEEP_BYTES" "$err" | tr '\n' ' '))"
    return 1
  fi
  if ! sudo -n mkdir "$probe" 2>"$err"; then
    CGROUP_UNAVAILABLE_REASON="mkdir $probe failed ($(head -c "$STDERR_KEEP_BYTES" "$err" | tr '\n' ' '))"
    return 1
  fi
  if [ ! -f "$probe/$CGROUP_MEMORY_MAX_FILE" ]; then
    sudo -n rmdir "$probe" 2>/dev/null || true
    CGROUP_UNAVAILABLE_REASON="a group under $CGROUP_ROOT has no $CGROUP_MEMORY_MAX_FILE: the memory controller is not enabled for children ($CGROUP_SUBTREE_FILE: $(tr '\n' ' ' <"$CGROUP_ROOT/$CGROUP_SUBTREE_FILE" 2>/dev/null || true))"
    return 1
  fi
  sudo -n rmdir "$probe" 2>/dev/null || warn "could not remove the probe group $probe"
  return 0
}

# cgroup_create PATH: a group holding nothing yet, limited to the memory limit
# with no swap, so reaching the limit is an OOM kill and not paging.
cgroup_create() {
  local path="$1" applied
  sudo -n mkdir "$path" || die "could not create the cgroup $path"
  root_write "$SATURATION_MEMORY_LIMIT_BYTES" "$path/$CGROUP_MEMORY_MAX_FILE" \
    || die "could not write $SATURATION_MEMORY_LIMIT_BYTES to $path/$CGROUP_MEMORY_MAX_FILE"
  if [ -f "$path/$CGROUP_SWAP_MAX_FILE" ]; then
    root_write "$CGROUP_NO_SWAP" "$path/$CGROUP_SWAP_MAX_FILE" \
      || die "could not write $CGROUP_NO_SWAP to $path/$CGROUP_SWAP_MAX_FILE"
  fi
  # The kernel rounds the limit down to a whole page, so a limit that is not
  # a multiple of the page size reads back smaller; anything else is a limit
  # that was not applied.
  applied="$(tr -d '[:space:]' <"$path/$CGROUP_MEMORY_MAX_FILE")"
  [[ "$applied" =~ $POSITIVE_INT_PATTERN ]] && [ "$applied" -le "$SATURATION_MEMORY_LIMIT_BYTES" ] \
    || die "$path/$CGROUP_MEMORY_MAX_FILE reads '$applied' after writing $SATURATION_MEMORY_LIMIT_BYTES"
}

# cgroup_remove PATH: the kernel empties a group a moment after its last
# process exits, so the removal is retried; a group left behind is a warning.
cgroup_remove() {
  local path="$1"
  [ -d "$path" ] || return 0
  for _ in $(seq 1 "$CGROUP_REMOVE_ATTEMPTS"); do
    if sudo -n rmdir "$path" 2>/dev/null; then return 0; fi
    sleep "$POLL_SECONDS"
  done
  warn "could not remove the cgroup $path (still holds: $(tr '\n' ' ' <"$path/$CGROUP_PROCS_FILE" 2>/dev/null || true))"
  return 0
}

# cgroup_oom_kills PATH: how many processes the kernel killed in the group at its limit.
cgroup_oom_kills() {
  local count=""
  if [ -r "$1/$CGROUP_EVENTS_FILE" ]; then
    count="$(awk -v key="$CGROUP_OOM_KILL_EVENT" '$1 == key { print $2 }' "$1/$CGROUP_EVENTS_FILE" 2>/dev/null || true)"
  fi
  echo "${count:-0}"
}

# cgroup_peak PATH: the group's peak charge in bytes (memory.peak, kernel 5.19 and later), else null.
cgroup_peak() {
  local peak=""
  if [ -r "$1/$CGROUP_PEAK_FILE" ]; then peak="$(tr -d '[:space:]' <"$1/$CGROUP_PEAK_FILE" 2>/dev/null || true)"; fi
  if [[ "$peak" =~ $POSITIVE_INT_PATTERN ]]; then echo "$peak"; else echo null; fi
}

# ─── The proxy ───────────────────────────────────────────────────────────────
# start_proxy CAP LOG: the proxy in the background, as baseline.sh starts it
# plus the cap. Its upstream is PROXY_UPSTREAM_FLAGS: the KWOK cluster's API
# server with its CA and the ServiceAccount's token, as baseline.sh gives
# them, or the fake upstream's URL alone. The subshell enters the cell's group before it becomes the
# proxy, so every page the proxy touches is charged to the group, and $! is
# the proxy's own pid: /proc/<pid>/status, the signals and `wait` all reach it.
PROXY_PID=""
CELL_CGROUP=""
start_proxy() {
  local cap="$1" log_file="$2"
  (
    if [ -n "$CELL_CGROUP" ]; then
      sudo -n sh -c "$ROOT_WRITE_SCRIPT" sh "$BASHPID" "$CELL_CGROUP/$CGROUP_PROCS_FILE" || exit "$CGROUP_JOIN_FAILED_EXIT"
      export GOMEMLIMIT="$PROXY_GOMEMLIMIT_BYTES"
    else
      unset GOMEMLIMIT
    fi
    OTEL_SDK_DISABLED=true exec "$PROXY_BIN" \
      --listen-addr="$LOOPBACK:$SATURATION_PROXY_PORT" --metrics-port="$SATURATION_PROXY_METRICS_PORT" \
      --tls-cert-file="$PROXY_CERT" --tls-key-file="$PROXY_KEY" \
      "${PROXY_UPSTREAM_FLAGS[@]}" \
      --auth-mode="$PROXY_AUTH_MODE" "--$PROXY_MAX_IN_FLIGHT_FLAG=$cap"
  ) >"$log_file" 2>&1 &
  PROXY_PID=$!
}

# wait_proxy_healthy LOG: baseline.sh's readiness wait. A proxy that does not
# answer is a cell that could not be measured, so it ends the run, with the
# end of its log in this one. The loop probes PROXY_START_TIMEOUT_SECONDS
# times and the line after it once more, so the message counts that one too.
wait_proxy_healthy() {
  local log_file="$1"
  for _ in $(seq 1 "$PROXY_START_TIMEOUT_SECONDS"); do
    curl -fsS --max-time "$HEALTH_PROBE_TIMEOUT_SECONDS" --cacert "$PROXY_CERT" -o /dev/null "$PROXY_HEALTHZ_URL" 2>/dev/null && return 0
    kill -0 "$PROXY_PID" 2>/dev/null || break
    sleep "$POLL_SECONDS"
  done
  if curl -fsS --max-time "$HEALTH_PROBE_TIMEOUT_SECONDS" --cacert "$PROXY_CERT" -o /dev/null "$PROXY_HEALTHZ_URL"; then return 0; fi
  echo "---- last $PROXY_LOG_TAIL_LINES lines of $log_file ----" >&2
  tail -n "$PROXY_LOG_TAIL_LINES" "$log_file" >&2 || true
  if ! kill -0 "$PROXY_PID" 2>/dev/null; then
    stop_process "$PROXY_PID"
    PROXY_PID=""
    if [ "$STOPPED_EXIT" -eq "$CGROUP_JOIN_FAILED_EXIT" ]; then
      die "the proxy's launcher could not enter the cgroup $CELL_CGROUP (exit $STOPPED_EXIT); see $log_file"
    fi
    die "$PROXY_BINARY exited $STOPPED_EXIT before answering $PROXY_HEALTHZ_URL; see $log_file"
  fi
  die "$PROXY_BINARY did not answer $PROXY_HEALTHZ_URL in $(( PROXY_START_TIMEOUT_SECONDS + 1 )) probes of up to ${HEALTH_PROBE_TIMEOUT_SECONDS}s each, ${POLL_SECONDS}s apart; see $log_file"
}

# ─── The fake upstream ───────────────────────────────────────────────────────
# start_fake_upstream LOG: the fake upstream in the background, once for the
# sweep; every cell's proxy forwards to this one process. It serves the
# profile's nodes, pods and events counts, the Pods padded when the profile
# sets pod_payload_bytes, and the Secrets of a profile that sets `secrets`,
# under the seeder's default seed:
# the generator's objects the seeder starts from, before the seeder moves
# them into its namespaces and drops the Pods' ownerReferences and status.
# Its page cache is left at the command's default. Stdout and
# stderr go to LOG, and its one line on stdout is what the wait below looks
# for. It runs under no `timeout`: it serves until the exit trap stops it.
# tests/test_scale_lane_wiring.py reads this function: its flags against the
# command's own, and that this is the one place its binary is run.
FAKE_UPSTREAM_PID=""
start_fake_upstream() {
  local log_file="$1"
  "$FAKE_UPSTREAM_BIN" --listen-addr "$LOOPBACK:$SATURATION_FAKE_UPSTREAM_PORT" --profile "$PROFILE_FILE" >"$log_file" 2>&1 &
  FAKE_UPSTREAM_PID=$!
}

# wait_fake_upstream_serving LOG: until the fake upstream has printed its
# serving line for the URL the proxy will be given, which it does once its
# listener is open. A process that exits first (a port in use, a profile it
# refuses) ends the wait at once; either way the run ends, with the end of
# its log in this one. The loop looks FAKE_UPSTREAM_START_PROBES times and
# the line after it once more.
wait_fake_upstream_serving() {
  local log_file="$1"
  for _ in $(seq 1 "$FAKE_UPSTREAM_START_PROBES"); do
    grep -qxF "$FAKE_UPSTREAM_SERVING_PREFIX$FAKE_UPSTREAM_URL" "$log_file" 2>/dev/null && return 0
    kill -0 "$FAKE_UPSTREAM_PID" 2>/dev/null || break
    sleep "$POLL_SECONDS"
  done
  if grep -qxF "$FAKE_UPSTREAM_SERVING_PREFIX$FAKE_UPSTREAM_URL" "$log_file"; then return 0; fi
  echo "---- last $PROXY_LOG_TAIL_LINES lines of $log_file ----" >&2
  tail -n "$PROXY_LOG_TAIL_LINES" "$log_file" >&2 || true
  die "$FAKE_UPSTREAM_BINARY did not print '$FAKE_UPSTREAM_SERVING_PREFIX$FAKE_UPSTREAM_URL' in $(( FAKE_UPSTREAM_START_PROBES + 1 )) looks at its log, ${POLL_SECONDS}s apart, or exited first; see $log_file"
}

# ─── The callers ─────────────────────────────────────────────────────────────
# page_path NAME: the path of one read, the same for every caller: one page
# of the collection.
page_path() { echo "${READ_PATHS[$1]}?limit=$PAGE_LIMIT"; }

# read_path NAME INDEX: the raw path of one read for caller INDEX.
read_path() {
  local path
  path="$(page_path "$1")"
  if [ "$SATURATION_DISTINCT_REQUESTS" -eq 1 ]; then path="$path&$DISTINCT_SELECTOR_PREFIX$2"; fi
  echo "$path"
}

# warm_up: the one read made through a fresh proxy before anything is
# measured or timed, under a bound, to nowhere. Behind a KWOK cluster it is a
# CLI read: also the check that the CLI reads through this proxy at all, and
# what fills the CLI's discovery cache before the callers share it. Behind
# the fake upstream, where no CLI caller runs, it is one request for one
# object: the check that the proxy forwards to the fake. Non-zero when the
# read failed or did not finish; the caller says which proxy it was.
warm_up() {
  if [ "$SATURATION_UPSTREAM" = "$UPSTREAM_FAKE" ]; then
    curl -fsS --max-time "$FAKE_READ_TIMEOUT_SECONDS" --cacert "$PROXY_CERT" -o /dev/null "$PROXY_BASE_URL$FAKE_WARMUP_PATH"
  else
    timeout -k "$CALLER_KILL_AFTER_SECONDS" "$SATURATION_CELL_SECONDS" \
      kubectl --kubeconfig "$CALLER_KUBECONFIG" --context "$PROXY_CONTEXT" "${WARMUP_READ[@]}" >/dev/null
  fi
}

# calibration_read PATH ERR: one read of PATH through the proxy, its body on
# stdout and its errors in ERR. A CLI read behind a KWOK cluster, bounded by
# a cell's length; behind the fake upstream the same request by `curl`,
# bounded by FAKE_READ_TIMEOUT_SECONDS, which exits non-zero for an answer
# that is not 2xx as the CLI does, and which sends no Accept header, as the
# generator sends none.
calibration_read() {
  if [ "$SATURATION_UPSTREAM" = "$UPSTREAM_FAKE" ]; then
    curl -fsS --max-time "$FAKE_READ_TIMEOUT_SECONDS" --cacert "$PROXY_CERT" -H "$FAKE_CALIBRATION_ACCEPT_HEADER" "$PROXY_BASE_URL$1" 2>"$2"
  else
    timeout -k "$CALLER_KILL_AFTER_SECONDS" "$SATURATION_CELL_SECONDS" \
      kubectl --kubeconfig "$CALLER_KUBECONFIG" --context "$PROXY_CONTEXT" get --raw "$1" 2>"$2"
  fi
}

# calibrate LABEL LOG: each read once through the running proxy, timed. A
# read that fails means the sweep's requests do not work here; one still
# running after a cell's length means no caller could finish one inside a
# cell. Either ends the run before a row is written.
CALIBRATION_JSON="[]"
calibrate() {
  local label="$1" proxy_log="$2" name path start seconds rc bytes
  local err="$TMP_DIR/calibration.err" size="$TMP_DIR/calibration.bytes"
  for name in "${READ_LIST[@]}"; do
    path="$(read_path "$name" "$CALIBRATION_CALLER_INDEX")"
    start="$(now_float)"
    set +e
    calibration_read "$path" "$err" | wc -c >"$size"
    rc="${PIPESTATUS[0]}"
    set -e
    seconds="$(elapsed "$start" "$(now_float)")"
    bytes="$(tr -d '[:space:]' <"$size")"
    if [ "$rc" -eq "$TIMEOUT_EXIT" ] || [ "$rc" -eq "$TIMEOUT_KILLED_EXIT" ]; then
      die "calibration ($label): the cell length of ${SATURATION_CELL_SECONDS}s is shorter than one $name read ($path) on this cluster, which was still running after ${seconds}s. No caller could finish a read inside a cell, so no cell was run. The sweep is meant for a smoke-sized cluster; seed a smaller profile or raise SATURATION_CELL_SECONDS."
    fi
    if [ "$rc" -ne 0 ]; then
      die "calibration ($label): the $name read ($path) through the proxy exited $rc after ${seconds}s: $(head -c "$STDERR_KEEP_BYTES" "$err" | tr '\n' ' '); see $proxy_log"
    fi
    [ "$bytes" -gt 0 ] || die "calibration ($label): the $name read ($path) through the proxy returned no bytes; see $proxy_log"
    log "calibration: $name read ($path) took ${seconds}s, $bytes bytes"
    CALIBRATION_JSON="$(jq -n --argjson acc "$CALIBRATION_JSON" --arg name "$name" --arg path "$path" \
      --arg seconds "$seconds" --argjson bytes "$bytes" \
      '$acc + [{name: $name, path: $path, seconds: ($seconds | tonumber), bytes: $bytes}]')"
  done
}

# run_calibration CAP: the calibration reads against a proxy of their own,
# started as a cell's is and stopped before the first cell. The reads fill
# that proxy's heap, cache and counters and no cell's, so every cell's idle
# memory and request counts are taken from the same state.
run_calibration() {
  local cap="$1"
  local proxy_log="$RUN_STEM-$CALIBRATION_LABEL-proxy.log"
  log "calibration: starting $PROXY_BINARY with --$PROXY_MAX_IN_FLIGHT_FLAG=$cap for one read of each kind (log $proxy_log)"
  if [ "$LIMIT_MODE" = "$MODE_CGROUP" ]; then
    CELL_CGROUP="$CGROUP_ROOT/$CGROUP_PREFIX-$$-$CALIBRATION_LABEL"
    cgroup_create "$CELL_CGROUP"
  fi
  start_proxy "$cap" "$proxy_log"
  wait_proxy_healthy "$proxy_log"
  warm_up || die "calibration: the warm-up read through the proxy failed or did not finish within ${WARMUP_BOUND_SECONDS}s; see $proxy_log"
  calibrate "$CALIBRATION_LABEL" "$proxy_log"
  stop_process "$PROXY_PID"
  PROXY_PID=""
  if [ -n "$CELL_CGROUP" ]; then
    cgroup_remove "$CELL_CGROUP"
    CELL_CGROUP=""
  fi
}

# classify_read RC STOPPING PROXY_ALIVE STDERR_FILE: how one CLI invocation
# ended, into READ_CLASS. RC is its exit code, STOPPING whether the cell was
# being stopped when it returned, PROXY_ALIVE whether the proxy still ran.
# The order is the rule: a read that succeeded counts whatever else is true;
# one that failed while the cell was stopping, at its own deadline or after
# the proxy died was cut off, whatever it printed; only then does its stderr
# say whether it was a 429 the retries did not outlast. It sets a variable
# and starts no process but the grep, so a caller pays nothing more per read.
# tests/test_scale_lane_wiring.py reads this function and evaluates its
# branches, so they keep the form they have: one test per `||` term, one
# assignment per branch.
READ_CLASS=""
classify_read() {
  local rc="$1" stopping="$2" proxy_alive="$3" err="$4"
  if [ "$rc" -eq 0 ]; then
    READ_CLASS="$CLASS_OK"
  elif [ "$stopping" = true ] || [ "$rc" -eq "$TIMEOUT_EXIT" ] || [ "$rc" -eq "$TIMEOUT_KILLED_EXIT" ] || [ "$proxy_alive" = false ]; then
    READ_CLASS="$CLASS_CUT_OFF"
  elif grep -qiE "$THROTTLED_STDERR_PATTERN" "$err"; then
    READ_CLASS="$CLASS_THROTTLED"
  else
    READ_CLASS="$CLASS_FAILED"
  fi
}

# caller_loop INDEX DEADLINE KILL_AT DIR: one caller, run in the background.
# It makes the reads of READ_LIST in order, over and over, until DEADLINE (epoch seconds)
# or until the stop file appears, and writes one line per CLI invocation to
# its own file: the read, the exit code and how it ended. Every invocation
# carries its own timeout to KILL_AT, so a caller ends by itself even when
# nothing stops it. A read that fails once the cell is being stopped, or once
# the proxy is gone, was cut off and is not a failure of the read: a dead
# proxy refuses every connection, and counting those would bury the reads
# that failed while it was serving.
caller_loop() {
  local index="$1" deadline="$2" kill_at="$3" dir="$4"
  local results="$dir/caller-$index.results" err="$dir/caller-$index.err"
  local failure_sample="$dir/caller-$index.failure" stop_file="$dir/$STOP_FILE_NAME"
  local read_name now rc stopping proxy_alive
  { echo "$CALLER_OOM_SCORE_ADJ" >"$OOM_SCORE_ADJ_FILE"; } 2>/dev/null || true
  while :; do
    for read_name in "${READ_LIST[@]}"; do
      now="$(now_seconds)"
      if [ -e "$stop_file" ] || [ "$now" -ge "$deadline" ]; then return 0; fi
      rc=0
      timeout -k "$CALLER_KILL_AFTER_SECONDS" "$(( kill_at - now ))" \
        kubectl --kubeconfig "$CALLER_KUBECONFIG" --context "$PROXY_CONTEXT" get --raw "$(read_path "$read_name" "$index")" >/dev/null 2>"$err" || rc=$?
      stopping=false
      proxy_alive=true
      if [ "$rc" -ne 0 ]; then
        if [ -e "$stop_file" ]; then stopping=true; fi
        if ! kill -0 "$PROXY_PID" 2>/dev/null; then proxy_alive=false; fi
      fi
      classify_read "$rc" "$stopping" "$proxy_alive" "$err"
      if [ "$READ_CLASS" = "$CLASS_FAILED" ] && [ ! -s "$failure_sample" ]; then
        head -c "$STDERR_KEEP_BYTES" "$err" >"$failure_sample"
      fi
      printf '%s %s %s\n' "$read_name" "$rc" "$READ_CLASS" >>"$results"
    done
  done
}

# run_generator WORKERS DIR LOG: the load generator as a cell's one caller,
# run in the background as a CLI caller is, so everything that watches, stops
# and reaps callers covers it: TERM reaches its `timeout`, which passes it on,
# and the generator then ends its run and still prints what it counted; KILL
# takes the process group `timeout` made. Its requests are the CLI callers':
# page_path for each read of READ_LIST, in the same order, and with distinct requests the
# same selector prefix, to which the generator appends the worker's index as
# read_path appends the caller's. It sends no token: the proxy runs
# PROXY_AUTH_MODE and reads none. Its run is a cell's length; the `timeout`
# adds the grace, since a `timeout` of the same length would fire as the
# generator ends by itself and report a finished run as timed out. Stdout is
# the result and nothing else; stderr goes to LOG. The exit code is written
# down for generator_result, which runs in the parent.
# tests/test_scale_lane_wiring.py reads this function: its flags against the
# generator's own, its paths, and the `timeout` the generator runs under.
run_generator() {
  local workers="$1" dir="$2" log_file="$3" read_name rc=0
  local -a arguments=(--base-url "$PROXY_BASE_URL" --ca-file "$PROXY_CERT" --workers "$workers" --duration "${SATURATION_CELL_SECONDS}s")
  for read_name in "${READ_LIST[@]}"; do arguments+=(--path "$(page_path "$read_name")"); done
  if [ "$SATURATION_DISTINCT_REQUESTS" -eq 1 ]; then arguments+=(--distinct-query "$DISTINCT_SELECTOR_PREFIX"); fi
  { echo "$CALLER_OOM_SCORE_ADJ" >"$OOM_SCORE_ADJ_FILE"; } 2>/dev/null || true
  timeout -k "$CALLER_KILL_AFTER_SECONDS" "$(( SATURATION_CELL_SECONDS + SATURATION_GRACE_SECONDS ))" \
    "$GENERATOR_BIN" "${arguments[@]}" >"$dir/$GENERATOR_RESULT_NAME" 2>"$log_file" || rc=$?
  echo "$rc" >"$dir/$GENERATOR_EXIT_NAME"
}

# generator_result LABEL DIR LOG: what the cell's generator left. Sets
# GENERATOR_JSON to the object it printed, or null; GENERATOR_EXIT to its
# exit code, or null when it was killed before one was written down; and
# GENERATOR_NOTE to what the row's outcome says about it, empty for a run
# that ended by itself with 2xx answers. The order is the rule. The
# generator's usage code ends the sweep: a command line it refused is this
# script's fault and every cell would repeat it, and a Go panic, which exits
# with the same code, is no result either. A result is a row whatever the exit code: 1
# says no request was answered 2xx, which is what the proxy did, and a
# generator the cell or its `timeout` ended on SIGTERM still printed its
# counts. No result is a row only when something ended the generator (the
# cell stopping it, its `timeout`, a kill); otherwise it could not start,
# and that ends the sweep too.
GENERATOR_JSON=null
GENERATOR_EXIT=null
GENERATOR_NOTE=""
generator_result() {
  local label="$1" dir="$2" log_file="$3" stderr_sample
  GENERATOR_JSON=null
  GENERATOR_EXIT=null
  GENERATOR_NOTE=""
  if [ -r "$dir/$GENERATOR_EXIT_NAME" ]; then GENERATOR_EXIT="$(tr -d '[:space:]' <"$dir/$GENERATOR_EXIT_NAME")"; fi
  [[ "$GENERATOR_EXIT" =~ $EXIT_CODE_PATTERN ]] || GENERATOR_EXIT=null
  GENERATOR_JSON="$(jq -c -s "$GENERATOR_RESULT_JQ" "$dir/$GENERATOR_RESULT_NAME" 2>/dev/null)" || GENERATOR_JSON=null
  [ -n "$GENERATOR_JSON" ] || GENERATOR_JSON=null
  stderr_sample="$(head -c "$STDERR_KEEP_BYTES" "$log_file" 2>/dev/null | tr '\n' ' ' || true)"
  if [ "$GENERATOR_EXIT" = "$GENERATOR_USAGE_EXIT" ]; then
    die "cell $label: $GENERATOR_BINARY exited $GENERATOR_EXIT (its usage code, for a command line it refused, which is a fault in this script; a panic exits $GENERATOR_EXIT as well): $stderr_sample; see $log_file"
  fi
  if [ "$GENERATOR_JSON" != null ]; then
    if [ "$GENERATOR_EXIT" = "$GENERATOR_FAILURE_EXIT" ]; then
      GENERATOR_NOTE="generator: no request was answered 2xx"
    elif [ "$GENERATOR_EXIT" = "$TIMEOUT_EXIT" ] || [ "$GENERATOR_EXIT" = "$TIMEOUT_KILLED_EXIT" ]; then
      GENERATOR_NOTE="generator: still running ${SATURATION_GRACE_SECONDS}s past the cell, ended there (exit $GENERATOR_EXIT); its counts are up to then"
    elif [ "$GENERATOR_EXIT" != 0 ]; then
      GENERATOR_NOTE="generator: exit $GENERATOR_EXIT"
    fi
  elif [ -n "$CELL_STOP_REASON" ] || [ "$GENERATOR_EXIT" = null ] || [ "$GENERATOR_EXIT" = "$TIMEOUT_EXIT" ] || [ "$GENERATOR_EXIT" = "$TIMEOUT_KILLED_EXIT" ]; then
    GENERATOR_NOTE="generator: ended before it printed a result (exit $GENERATOR_EXIT)"
  else
    die "cell $label: $GENERATOR_BINARY exited $GENERATOR_EXIT and printed no result, so it could not start: $stderr_sample; see $log_file"
  fi
}

CALLER_PIDS=()
callers_alive() {
  local pid
  for pid in ${CALLER_PIDS[@]+"${CALLER_PIDS[@]}"}; do
    if kill -0 "$pid" 2>/dev/null; then return 0; fi
  done
  return 1
}

# signal_callers TERM|KILL: TERM ends each caller's running read through its
# `timeout`, which passes the signal on; the caller then sees the stop file
# and returns. KILL takes the caller and the process group `timeout` made for
# the read, for a caller that TERM did not end.
signal_callers() {
  local signal="$1" pid child
  for pid in ${CALLER_PIDS[@]+"${CALLER_PIDS[@]}"}; do
    kill -0 "$pid" 2>/dev/null || continue
    if [ "$signal" = KILL ]; then
      for child in $(pgrep -P "$pid" 2>/dev/null || true); do
        kill -KILL -- "-$child" 2>/dev/null || kill -KILL "$child" 2>/dev/null || true
      done
      kill -KILL "$pid" 2>/dev/null || true
    else
      pkill -TERM -P "$pid" 2>/dev/null || true
    fi
  done
}

reap_callers() {
  local pid
  for pid in ${CALLER_PIDS[@]+"${CALLER_PIDS[@]}"}; do wait "$pid" 2>/dev/null || true; done
  CALLER_PIDS=()
}

# request_stop REASON: stop the cell's callers before their time. The first reason is the one kept.
CELL_DIR=""
CELL_STOP_REASON=""
CELL_STOP_AT=0
request_stop() {
  if [ -z "$CELL_STOP_REASON" ]; then
    CELL_STOP_REASON="$1"
    CELL_STOP_AT="$(now_seconds)"
    : >"$CELL_DIR/$STOP_FILE_NAME"
    log "stopping the callers early: $1"
  fi
}

# read_generator_cpu: the CPU time the cell's generator has used so far, kept
# as the latest reading, for a sweep behind the fake upstream only: that
# table alone has the column, and a sweep behind a cluster looks for nothing.
# The CPU is the generator's own process, not its `timeout`, which uses
# none: the generator is the child named GENERATOR_BINARY of the child named
# TIMEOUT_COMMAND of the cell's one caller, the subshell run_generator runs
# in, looked up with pgrep until it is found. It is read as the proxy's is
# outside a group. Once the generator has exited there is nothing to read,
# so the figure is its last sample's, up to one sample interval short of
# what it used; a generator never seen leaves it empty, and the row null.
GENERATOR_PID=""
LAST_GENERATOR_CPU_USEC=""
read_generator_cpu() {
  local wrapper usec
  [ -n "$FAKE_UPSTREAM_PID" ] || return 0
  if [ -z "$GENERATOR_PID" ] && [ "${#CALLER_PIDS[@]}" -gt 0 ]; then
    wrapper="$(pgrep -n -P "${CALLER_PIDS[0]}" -x "$TIMEOUT_COMMAND" 2>/dev/null || true)"
    if [ -n "$wrapper" ]; then GENERATOR_PID="$(pgrep -n -P "$wrapper" -x "$GENERATOR_BINARY" 2>/dev/null || true)"; fi
  fi
  usec="$(pid_cpu_usec "$GENERATOR_PID")"
  if [ -n "$usec" ]; then LAST_GENERATOR_CPU_USEC="$usec"; fi
}

# sample_cell: one reading of the proxy while the callers run. A scrape that
# fails is counted, not fatal: a busy machine can miss one, and the reading
# after the callers is the one that must succeed.
PEAK_SLOTS=0
PEAK_RSS_BYTES=0
LAST_HWM_BYTES=null
SAMPLES_OK=0
SAMPLES_FAILED=0
sample_cell() {
  local slots rss hwm
  if scrape "$CELL_DIR/metrics.new"; then
    mv "$CELL_DIR/metrics.new" "$CELL_DIR/metrics.last"
    SAMPLES_OK=$(( SAMPLES_OK + 1 ))
    slots="$(metric_value "$CELL_DIR/metrics.last" "$PROXY_SLOTS_IN_USE_METRIC")"
    if [ -n "$slots" ] && [ "$slots" -gt "$PEAK_SLOTS" ]; then PEAK_SLOTS="$slots"; fi
  else
    SAMPLES_FAILED=$(( SAMPLES_FAILED + 1 ))
  fi
  rss="$(proc_mem "$PROXY_PID" VmRSS)"
  hwm="$(proc_mem "$PROXY_PID" VmHWM)"
  if [ "$rss" != null ] && [ "$rss" -gt "$PEAK_RSS_BYTES" ]; then PEAK_RSS_BYTES="$rss"; fi
  if [ "$hwm" != null ]; then LAST_HWM_BYTES="$hwm"; fi
  read_proxy_cpu
  read_generator_cpu
}

# ─── The record ──────────────────────────────────────────────────────────────
# append_row ROW: one finished cell's row, on disk before the next cell starts.
ROWS_FILE=""
append_row() { printf '%s\n' "$1" >>"$ROWS_FILE"; }

# build_record INTERRUPTED: the record, from the rows file. INTERRUPTED is
# null when the file holds a row for every cell, else an object saying why it
# does not; a complete sweep's record has no such key. `sweep.caller` is
# there for a generator sweep only, so a CLI sweep's record is what it was
# before there was a choice, and `sweep.upstream` for a sweep behind the
# fake upstream only, for the same reason. Written beside its final name
# and moved there only once jq has succeeded: a redirect straight to the
# record would truncate it before jq ran, and a failure here would leave an
# empty file where the sweep's data should be. The rows file goes once the
# record holds its rows; should the record not build, it stays. From then on
# the exit trap owes the table and no longer the record. Non-zero when the
# record was not written; every step is checked, since a caller that tests
# the result runs this without `set -e`.
RECORD_OWED=false
TABLE_OWED=false
build_record() {
  local interrupted="$1" finished_at elapsed_seconds git_commit host_nproc host_mem_total profile_json
  finished_at="$(now_iso)"
  elapsed_seconds=$(( $(now_seconds) - STARTED_SECONDS ))
  git_commit="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
  host_nproc="$(nproc 2>/dev/null || echo null)"
  host_mem_total="$(meminfo_bytes "$MEMINFO_TOTAL_KEY")"
  profile_json="$(jq --arg name "$PROFILE_NAME" '{name: $name} + .' "$PROFILE_FILE")" || return 1
  jq -n \
    --argjson schema_version "$SCHEMA_VERSION" --arg git_commit "$git_commit" \
    --argjson profile "$profile_json" \
    --arg cluster_name "$NAME" --argjson nproc "$host_nproc" --argjson mem_total "${host_mem_total:-null}" \
    --arg sweep "$SWEEP" --argjson caps "$CAPS_JSON" --argjson callers "$CALLERS_JSON" \
    --argjson cell_seconds "$SATURATION_CELL_SECONDS" --argjson grace_seconds "$SATURATION_GRACE_SECONDS" \
    --argjson expected_seconds "$EXPECTED_SECONDS" --argjson elapsed_seconds "$elapsed_seconds" \
    --arg limit_mode "$LIMIT_MODE" --arg limit_description "$LIMIT_DESCRIPTION" \
    --argjson limit_bytes "$SATURATION_MEMORY_LIMIT_BYTES" --argjson gomemlimit_bytes "$PROXY_GOMEMLIMIT_BYTES" \
    --argjson host_floor "$SATURATION_HOST_MEMORY_FLOOR_BYTES" \
    --argjson calibration "$CALIBRATION_JSON" --argjson distinct "$SATURATION_DISTINCT_REQUESTS" \
    --arg caller "$SATURATION_CALLER" --arg generator_caller "$CALLER_GENERATOR" \
    --arg upstream "$SATURATION_UPSTREAM" --arg fake_upstream "$UPSTREAM_FAKE" \
    --rawfile rows_text "$ROWS_FILE" --argjson interrupted "$interrupted" \
    --arg started_at "$STARTED_AT" --arg finished_at "$finished_at" \
    "\$rows_text | $ROWS_PARSE_JQ | "'{
      schema_version: $schema_version,
      git_commit: $git_commit,
      profile: $profile,
      cluster: {name: $cluster_name},
      host: {nproc: $nproc, mem_total_bytes: $mem_total, mem_available_floor_bytes: $host_floor},
      sweep: ({
        name: $sweep, caps: $caps, callers: $callers,
        cell_seconds: $cell_seconds, grace_seconds: $grace_seconds,
        reads: $calibration, distinct_requests: ($distinct == 1),
        estimated_seconds: $expected_seconds, elapsed_seconds: $elapsed_seconds
      } + (if $caller == $generator_caller then {caller: $caller} else {} end) + (if $interrupted == null then {} else {
        interrupted: ($interrupted + {
          cells_finished: ($rows | length), last_finished_cell: ($rows | last | {cap: .cap, callers: .callers}),
          rows_dropped: (($lines | length) - ($rows | length))
        })
      } end) + (if $upstream == $fake_upstream then {upstream: $upstream} else {} end)),
      memory_limit: {
        mode: $limit_mode, description: $limit_description, limit_bytes: $limit_bytes,
        gomemlimit_bytes: (if $limit_mode == "cgroup" then $gomemlimit_bytes else null end)
      },
      rows: $rows,
      started_at: $started_at,
      finished_at: $finished_at
    }' >"$RESULT_FILE$PARTIAL_SUFFIX" || return 1
  mv "$RESULT_FILE$PARTIAL_SUFFIX" "$RESULT_FILE" || return 1
  RECORD_OWED=false
  TABLE_OWED=true
  rm -f "$ROWS_FILE"
}

# record_sweep REASON: the record, complete when the rows file holds a
# readable row for every cell, whatever ended the script, and otherwise
# marked interrupted for REASON (when empty: the sweep ran, and a row is
# unreadable). Non-zero, with the rows file left, when no row can be read or
# the record did not build.
record_sweep() {
  local reason="${1:-$REASON_ROWS_UNREADABLE}" readable interrupted=null
  readable="$(jq -R -s -r "$ROWS_PARSE_JQ"' | $rows | length' "$ROWS_FILE")" || return 1
  [ "$readable" -gt 0 ] || return 1
  if [ "$readable" -ne "$CELL_COUNT" ]; then
    interrupted="$(jq -n -c --arg reason "$reason" --arg running "$RUNNING_CELL" --argjson planned "$CELL_COUNT" \
      '{reason: $reason, cells_planned: $planned, running_cell: (if $running == "" then null else $running end)}')" || return 1
  fi
  build_record "$interrupted"
}

# write_summary: the table, from the record on disk, to stdout, to its file
# and to the job summary, which is only ever appended to. Non-zero when it
# could not be written; the record stays either way. The exit trap stops
# owing the table once its file is in place. A signal between the append and
# that point sends the trap through here again, so the append is marked as
# started before it is made: the job summary gets the table once at most, and
# a signal on that one line costs it the table, which stdout and the file have.
# The caller decides the note under the heading and the callers' columns: a
# generator sweep has the generator's, a CLI sweep the CLI's, and neither
# table carries the other's as empty columns. The record's upstream decides
# the heading, how the reads before the first cell are named, and one passage
# (the record's reads decide one sentence of it: a Secret answer is identity
# bytes, the other reads' gzip)
# of the generator's note: behind the fake upstream it says what that
# upstream is and what a sweep behind it cannot show, in place of the
# sentence on the API server, and the generator's table gains four columns:
# the fake's CPU over the cell and its peak resident set since it started,
# the generator's CPU, and the bytes the generator read per 2xx answer,
# compressed where the answer was. The generator's latencies are
# shown only for a cell with 2xx answers (the record keeps its zeros), and
# `errors and non-2xx` is its requests that failed below HTTP plus those
# completed with another status than 2xx.
SUMMARY_APPEND_STARTED=false
write_summary() {
  local summary
  summary="$(jq -r --arg name "$NAME" --arg file "$RESULT_FILE" --argjson mib "$MIB" --arg column "$RSS_GROWTH_COLUMN" \
    --arg secret_read "$FAKE_ONLY_READ" \
    --arg fake_upstream "$UPSTREAM_FAKE" --arg fake_binary "$FAKE_UPSTREAM_BINARY" --argjson static_idle "$PROXY_STATIC_IDLE_CONNECTIONS" \
    --arg generator_caller "$CALLER_GENERATOR" --arg generator_binary "$GENERATOR_BINARY" '
    def mib: if . == null then "n/a" else (((. / $mib * 10) | round) / 10 | tostring) end;
    def one_decimal: if . == null then "n/a" else (((. * 10) | round) / 10 | tostring) end;
    def mib_fine: (((. / $mib * 100) | round) / 100 | tostring);
    def secret_reads: [.sweep.reads[] | select(.name == $secret_read)] | length;
    def answers: if secret_reads == 0
      then "The answers in the cells are gzip, since the generator asks for it and reads the bytes without inflating them, which `MiB on the wire per 2xx` shows; the sizes of the reads listed below this note are of identity bytes."
      elif secret_reads == (.sweep.reads | length)
      then "The answers in the cells are identity bytes: the proxy re-encodes a Secret answer after redacting it and sends it uncompressed, whatever the generator asks for, so `MiB on the wire per 2xx` is the size of the redacted page; the sizes of the reads listed below this note are of identity bytes too."
      else "The answers in the cells are gzip, since the generator asks for it and reads the bytes without inflating them, except those of the `\($secret_read)` read, which are identity bytes: the proxy re-encodes a Secret answer after redacting it and sends it uncompressed. `MiB on the wire per 2xx` averages both kinds; the sizes of the reads listed below this note are of identity bytes." end;
    def rss_growth_per_slot: if .skipped or .peak_slots_in_use == 0 or .proxy.peak_vm_rss_bytes == null or .proxy.idle_vm_rss_bytes == null
      then "n/a" else ((.proxy.peak_vm_rss_bytes - .proxy.idle_vm_rss_bytes) / .peak_slots_in_use | mib) end;
    (.sweep.caller == $generator_caller) as $generator
    | (.sweep.upstream == $fake_upstream) as $fake
    | "## Proxy saturation: \(.sweep.name) sweep, \(.profile.name) on \(if $fake then "a fake upstream, run label" else "kwok cluster" end) \($name) (\(.git_commit[0:12]))",
    "",
    (.sweep.interrupted | if . == null then empty else
      "**Interrupted: \(.reason); the last row is cell cap \(.last_finished_cell.cap), N \(.last_finished_cell.callers).** \(.cells_finished) of the \(.cells_planned) cells have a row below\(if .running_cell == null then "" else "; cell `\(.running_cell)` was running and has none" end)\(if .rows_dropped > 0 then "; \(.rows_dropped) line(s) of the rows file could not be read and are left out" else "" end). A cell without a row was not run or did not finish.",
      ""
    end),
    "One proxy process per cell, `--auth-mode=none`; \(.sweep.cell_seconds) s of callers per cell\(if $generator then ", where a request still in flight is cut off" else " plus up to \(.sweep.grace_seconds) s for reads in flight" end). Took \(.sweep.elapsed_seconds) s (estimated \(.sweep.estimated_seconds) s).",
    "",
    (if $generator then
      "Read this first: the callers of a cell are the workers of one `\($generator_binary)` process. They share one HTTP transport and keep one connection each, so a read costs this machine\(if .host.nproc == null then "" else " (\(.host.nproc) CPUs)" end) a round trip and not a process start, and the rows of one cap can be compared: the N at which the 2xx rate stops rising while the p99 and the refusals grow is where this proxy process stopped serving more. Trust that only where the whole-host CPU column is well under 100%; near 100% the machine was the limit, not the proxy. \(if $fake then "The upstream here is no API server: every cell forwarded to one `\($fake_binary)` process on this machine, which generates and encodes each page of the `\(.profile.name)` profile counts once, replays the stored bytes after that (in gzip for a request that accepts it), and puts no limit on the requests it serves at once. A 2xx rate that stops rising points to the proxy, provided the whole-host CPU column is well under 100%, the `fake CPU cores` column is low and `errors and non-2xx` is 0; where the host was busy the machine was the limit. The three CPU columns, of the proxy, the fake and the generator, say which of them used the machine. \(answers) The `upstream 429` column should be 0, since the fake refuses nothing. Do not compare a row here with a row of a sweep against a kwok cluster: the pages, what the upstream costs and the path the proxy takes to its upstream all differ. What this upstream leaves out: the pages are synthetic, the generator objects as they are, not what a cluster stores and returns; nothing is authenticated or authorised upstream, so no credentials, token refresh or RBAC; and the proxy reaches it over plain HTTP/1.1 through its static transport, so its upstream TLS is not exercised, and that transport keeps at most \($static_idle) idle connections, so with more slots in use than that it may close a connection and dial again." else "A low rate was the proxy at its limit only where the `upstream 429` and `errors and non-2xx` columns are 0: the API server behind the proxy runs on this machine too, and what it throttles or fails is counted there, not as the proxy refusing." end) There is no warm-up, so each worker counts its dial and TLS handshake in its first request, and at a high N the p99 can be those. What still limits the reading: the workers are a closed loop (each sends its next request only when the last has ended, and one waiting out a refusal sends nothing, so the latencies are service times and the concurrency offered falls as the refusals grow); the generator speaks HTTP/1.1 on one connection per worker, where the CLI negotiates HTTP/2; the pages are those of the `\(.profile.name)` profile, small ones on `smoke`; and this is one proxy process, not the two-replica Deployment. The table alone is not yet what to size the in-flight cap with."
    else
      "Read this first: every read is a new `kubectl` process, so the request rate in each row was set by the callers and this machine\(if .host.nproc == null then "" else " (\(.host.nproc) CPUs)" end), not necessarily by the proxy. The rows are observations at that rate. They do not locate the proxy saturation point, and the table must not be used to size the in-flight cap. A host near 100% busy with the proxy averaging a fraction of a core means the machine, not the proxy, was the limit in that cell."
    end),
    "",
    "Each caller loops over single-page raw reads, one request each\(if .sweep.distinct_requests then ", with a field selector of its own that excludes nothing so no two callers share an upstream fetch" else ", identical for every caller, so the proxy may answer several from one upstream fetch" end). Not comparable with the baseline table, which times whole `kubectl get -o json` commands. One read alone, before the first cell:",
    "",
    (.sweep.reads[] | "- `\(.name)`: \(if $fake then "one `GET \(.path)` through the proxy" else "`kubectl get --raw \(.path)`" end), \(.seconds) s, \(.bytes | mib) MiB"),
    "",
    "Memory limit mode: \(.memory_limit.description). The limit is \(.memory_limit.limit_bytes | mib) MiB.",
    "",
    (if $generator then
      "| N | cap | peak slots in use | capacity | shared-cap refusals | throttled responses | 2xx requests per second | 2xx p50 ms | 2xx p99 ms | refusals the generator got | upstream 429 | exhausted after retries | errors and non-2xx | peak RSS MiB | VmHWM MiB | \($column) | proxy CPU, average cores used | whole-host CPU busy % |\(if $fake then " fake CPU cores | fake peak RSS since start MiB | generator CPU cores | MiB on the wire per 2xx |" else "" end) limit mode | outcome |",
      "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\(if $fake then " ---: | ---: | ---: | ---: |" else "" end) --- | --- |"
    else
      "| N | cap | peak slots in use | capacity | shared-cap refusals | throttled responses | kubectl runs | kubectl failures | of them 429 after retries | cut off | peak RSS MiB | VmHWM MiB | \($column) | proxy CPU, average cores used | whole-host CPU busy % | limit mode | outcome |",
      "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |"
    end),
    (.rows[] | if .skipped
      then "| \(.callers) | \(.cap) |\(if $generator then " n/a | n/a | n/a |" else "" end)\(if $fake then " n/a | n/a | n/a | n/a |" else "" end) n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | \(.limit_mode) | \(.outcome) |"
      elif $generator
      then "| \(.callers) | \(.cap) | \(.peak_slots_in_use) | \(.slots_capacity) | \(.slots_refused_total) | \(.throttled_responses) | \(.generator.result.requests_per_second_2xx | one_decimal) | \(if .generator.result.by_status_class["2xx"] > 0 then .generator.result.latency_2xx_ms.p50 | one_decimal else "n/a" end) | \(if .generator.result.by_status_class["2xx"] > 0 then .generator.result.latency_2xx_ms.p99 | one_decimal else "n/a" end) | \(.generator.result.refusals // "n/a") | \(.generator.result.upstream_429 // "n/a") | \(.generator.result.exhausted_after_retries // "n/a") | \(if .generator.result == null then "n/a" else .generator.result.errors + .generator.result.requests_completed - .generator.result.by_status_class["2xx"] end) | \(.proxy.peak_vm_rss_bytes | mib) | \(.proxy.vm_hwm_bytes | mib) | \(rss_growth_per_slot) | \(.cpu.proxy_cpu_cores_average | one_decimal) | \(.cpu.host_cpu_busy_percent | one_decimal) |\(if $fake then " \(.upstream.cpu_cores_average | one_decimal) | \(.upstream.vm_hwm_since_start_bytes | mib) | \(.caller_cpu.cpu_cores_average | one_decimal) | \(if .generator.result == null or .generator.result.by_status_class["2xx"] == 0 then "n/a" else (.generator.result.bytes_read / .generator.result.by_status_class["2xx"] | mib_fine) end) |" else "" end) \(.limit_mode) | \(.outcome) |"
      else "| \(.callers) | \(.cap) | \(.peak_slots_in_use) | \(.slots_capacity) | \(.slots_refused_total) | \(.throttled_responses) | \(.kubectl.runs) | \(.kubectl.failures) | \(.kubectl.throttled_after_retries) | \(.kubectl.cut_off) | \(.proxy.peak_vm_rss_bytes | mib) | \(.proxy.vm_hwm_bytes | mib) | \(rss_growth_per_slot) | \(.cpu.proxy_cpu_cores_average | one_decimal) | \(.cpu.host_cpu_busy_percent | one_decimal) | \(.limit_mode) | \(.outcome) |"
      end),
    "",
    "`\($column)` is the peak RSS less the RSS before the callers started, over the peak slots in use, on the `\(.profile.name)` profile and its pages: what this run showed, not what a slot costs.",
    "",
    "Record: `\($file)`"
  ' "$RESULT_FILE")" || return 1
  echo "$summary"
  printf '%s\n' "$summary" >"$TABLE_FILE$PARTIAL_SUFFIX" || return 1
  mv "$TABLE_FILE$PARTIAL_SUFFIX" "$TABLE_FILE" || return 1
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ] && [ "$SUMMARY_APPEND_STARTED" = false ]; then
    SUMMARY_APPEND_STARTED=true
    printf '%s\n' "$summary" >>"$GITHUB_STEP_SUMMARY" || return 1
  fi
  TABLE_OWED=false
}

# record_at_exit EXIT_CODE: what the exit trap writes for a script that ended
# while it still owed the record: the record and the table from the rows on
# disk, saying why it stopped and which row is the last when a cell has none.
# A sweep that finished no cell writes neither, as before. Each failure has
# its own warning: once the record is built the rows file is gone.
RUNNING_CELL=""
STOP_SIGNAL=""
record_at_exit() {
  local exit_code="$1" reason
  if [ ! -s "$ROWS_FILE" ]; then
    rm -f "$ROWS_FILE"
    return 0
  fi
  if [ -n "$STOP_SIGNAL" ]; then reason="the sweep was stopped by $STOP_SIGNAL"; else reason="the sweep stopped with exit code $exit_code"; fi
  if ! record_sweep "$reason"; then
    warn "$reason; the record could not be built, and the rows of the cells that finished are in $ROWS_FILE"
    return 0
  fi
  if ! write_summary; then
    warn "$reason; wrote $RESULT_FILE, but the table could not be built from it"
    return 0
  fi
  warn "$reason; wrote the cells that finished to $RESULT_FILE and $TABLE_FILE"
}

# cleanup: the exit trap. The record comes first, before anything is waited
# for: a cancelled job is killed seconds after its signal. A script that
# ended between the record and the table owes only the table. A second signal
# must not end the trap half way, so both are ignored from here. The proxy
# gets EXIT_STOP_TIMEOUT_SECONDS between SIGTERM and SIGKILL and the fake
# upstream, after it, FAKE_UPSTREAM_STOP_TIMEOUT_SECONDS; the callers get
# both at once, since nothing counts their reads any more. This is the one
# place the fake upstream is stopped, however the script ends.
TMP_DIR=""
cleanup() {
  local exit_code=$?
  trap '' INT TERM
  if [ "$RECORD_OWED" = true ]; then
    RECORD_OWED=false
    record_at_exit "$exit_code" || true
  elif [ "$TABLE_OWED" = true ]; then
    TABLE_OWED=false
    rm -f "$ROWS_FILE"
    write_summary || warn "the table could not be built from $RESULT_FILE, which stays"
  fi
  if [ -n "$CELL_DIR" ] && [ -d "$CELL_DIR" ]; then : >"$CELL_DIR/$STOP_FILE_NAME"; fi
  signal_callers TERM
  signal_callers KILL
  if [ -n "$PROXY_PID" ] && kill -0 "$PROXY_PID" 2>/dev/null; then
    stop_process "$PROXY_PID" "$EXIT_STOP_TIMEOUT_SECONDS"
  fi
  if [ -n "$FAKE_UPSTREAM_PID" ] && kill -0 "$FAKE_UPSTREAM_PID" 2>/dev/null; then
    stop_process "$FAKE_UPSTREAM_PID" "$FAKE_UPSTREAM_STOP_TIMEOUT_SECONDS"
  fi
  if [ -n "$CELL_CGROUP" ]; then cgroup_remove "$CELL_CGROUP"; fi
  if [ -n "${RESULT_FILE:-}" ]; then rm -f "$RESULT_FILE$PARTIAL_SUFFIX"; fi
  if [ -n "${TABLE_FILE:-}" ]; then rm -f "$TABLE_FILE$PARTIAL_SUFFIX"; fi
  if [ -n "$TMP_DIR" ]; then rm -rf "$TMP_DIR"; fi
  return 0
}
trap cleanup EXIT
# A signal ends the script through the exit trap, so the rows on disk become a
# record. Without these, a SIGINT that reaches only this shell is dropped
# when the command it was waiting on exits normally.
on_signal() {
  trap '' INT TERM
  STOP_SIGNAL="$1"
  exit "$2"
}
trap 'on_signal "$SIGNAL_INT" "$SIGINT_EXIT"' INT
trap 'on_signal "$SIGNAL_TERM" "$SIGTERM_EXIT"' TERM

# ─── One cell ────────────────────────────────────────────────────────────────
# run_cell CAP CALLERS: appends one row to the rows file. Behind the fake
# upstream the row also carries `upstream`, the CPU that process used over
# the cell's CPU window, read as the proxy's is outside a group, and its
# peak resident set since it started, and `caller_cpu`, the generator's CPU
# over the same window; a row behind a KWOK cluster has neither key.
HOST_MEMORY_CUT_CALLERS=""
run_cell() {
  local cap="$1" callers="$2"
  local label="cap$cap-n$callers"
  local proxy_log="$RUN_STEM-$label-proxy.log" generator_log="$RUN_STEM-$label-generator.log"
  local started deadline kill_at hard_stop_at now available index
  local capacity slots_after refused by_outcome throttled metrics_source oom_kills group_peak idle_rss
  local proxy_died=false host_memory_cut=false min_available=null outcome results_json failure_sample cell_seconds
  local cpu_start_usec cpu_start_at host_cpu_start host_cpu_end cpu_json row caller_summary
  local fake_cpu_start_usec fake_cpu_start_at fake_cpu_end_usec fake_cpu_end_at fake_hwm

  RUNNING_CELL="$label"
  CELL_DIR="$TMP_DIR/$label"
  mkdir -p "$CELL_DIR"
  CELL_STOP_REASON=""
  CELL_STOP_AT=0
  PEAK_SLOTS=0
  PEAK_RSS_BYTES=0
  LAST_HWM_BYTES=null
  SAMPLES_OK=0
  SAMPLES_FAILED=0
  GENERATOR_PID=""
  LAST_GENERATOR_CPU_USEC=""

  log "cell $label: starting $PROXY_BINARY with --$PROXY_MAX_IN_FLIGHT_FLAG=$cap (memory limit mode: $LIMIT_MODE; log $proxy_log)"
  if [ "$LIMIT_MODE" = "$MODE_CGROUP" ]; then
    CELL_CGROUP="$CGROUP_ROOT/$CGROUP_PREFIX-$$-$label"
    cgroup_create "$CELL_CGROUP"
  fi
  start_proxy "$cap" "$proxy_log"
  wait_proxy_healthy "$proxy_log"
  # Once a cell, under the bound a calibration read has.
  warm_up || die "cell $label: the warm-up read through the proxy failed or did not finish within ${WARMUP_BOUND_SECONDS}s; see $proxy_log"
  scrape "$CELL_DIR/metrics.last" \
    || die "cell $label: the proxy's metrics port $SATURATION_PROXY_METRICS_PORT did not answer before the callers started; see $proxy_log"
  capacity="$(metric_value "$CELL_DIR/metrics.last" "$PROXY_SLOTS_CAPACITY_METRIC")"
  [ -n "$capacity" ] \
    || die "cell $label: the proxy's metrics carry no $PROXY_SLOTS_CAPACITY_METRIC series; the name in this script no longer matches the proxy's"
  [ "$capacity" -eq "$cap" ] \
    || die "cell $label: the proxy reports a capacity of $capacity slots after --$PROXY_MAX_IN_FLIGHT_FLAG=$cap; the flag did not take"
  # The cell's baseline, at the same point in every cell: a fresh proxy that
  # has served the warm-up read and nothing else.
  idle_rss="$(proc_mem "$PROXY_PID" VmRSS)"
  # The CPU window opens here too, so the proxy's start and the warm-up read
  # are outside it, as the calibration proxy is.
  if [ -n "$CELL_CGROUP" ] && [ -r "$CELL_CGROUP/$CGROUP_CPU_STAT_FILE" ]; then
    PROXY_CPU_SOURCE="$CPU_SOURCE_CGROUP"
  else
    PROXY_CPU_SOURCE="$CPU_SOURCE_PROC"
  fi
  LAST_PROXY_CPU_USEC=""
  LAST_PROXY_CPU_AT=""
  read_proxy_cpu
  cpu_start_usec="$LAST_PROXY_CPU_USEC"
  cpu_start_at="$LAST_PROXY_CPU_AT"
  host_cpu_start="$(host_cpu_ticks)"
  # The fake upstream's CPU over the same window; empty, as its pid is, in a
  # sweep that has none.
  fake_cpu_start_usec="$(pid_cpu_usec "$FAKE_UPSTREAM_PID")"
  fake_cpu_start_at="$(now_float)"

  started="$(now_seconds)"
  deadline=$(( started + SATURATION_CELL_SECONDS ))
  kill_at=$(( deadline + SATURATION_GRACE_SECONDS ))
  hard_stop_at=$(( kill_at + CALLER_KILL_AFTER_SECONDS + CALLER_REAP_MARGIN_SECONDS ))
  CALLER_PIDS=()
  if [ "$SATURATION_CALLER" = "$CALLER_GENERATOR" ]; then
    log "cell $label: one $GENERATOR_BINARY with $callers workers for ${SATURATION_CELL_SECONDS}s (log $generator_log)"
    run_generator "$callers" "$CELL_DIR" "$generator_log" &
    CALLER_PIDS+=("$!")
  else
    log "cell $label: $callers callers for ${SATURATION_CELL_SECONDS}s, then up to ${SATURATION_GRACE_SECONDS}s for the reads in flight"
    for index in $(seq 1 "$callers"); do
      caller_loop "$index" "$deadline" "$kill_at" "$CELL_DIR" &
      CALLER_PIDS+=("$!")
    done
  fi

  while callers_alive; do
    sample_cell
    now="$(now_seconds)"
    if [ "$proxy_died" = false ] && ! kill -0 "$PROXY_PID" 2>/dev/null; then
      proxy_died=true
      request_stop "the proxy exited $(( now - started ))s into the cell"
    fi
    available="$(meminfo_bytes "$MEMINFO_AVAILABLE_KEY")"
    if [ -n "$available" ]; then
      if [ "$min_available" = null ] || [ "$available" -lt "$min_available" ]; then min_available="$available"; fi
      if [ "$available" -lt "$SATURATION_HOST_MEMORY_FLOOR_BYTES" ] && [ "$host_memory_cut" = false ]; then
        host_memory_cut=true
        request_stop "the host's MemAvailable fell to $available bytes, under the floor of $SATURATION_HOST_MEMORY_FLOOR_BYTES, $(( now - started ))s into the cell"
      fi
    fi
    if [ "$now" -ge "$hard_stop_at" ]; then
      request_stop "callers were still running ${CALLER_REAP_MARGIN_SECONDS}s after their last read's own timeout"
    fi
    if [ -n "$CELL_STOP_REASON" ]; then
      if [ "$now" -ge $(( CELL_STOP_AT + STOP_TIMEOUT_SECONDS )) ]; then signal_callers KILL; else signal_callers TERM; fi
    fi
    sleep "$SAMPLE_INTERVAL_SECONDS"
  done
  reap_callers
  cell_seconds=$(( $(now_seconds) - started ))
  # The CPU window closes with the callers. A proxy that died outside a group
  # keeps the reading its last sample took.
  read_proxy_cpu
  host_cpu_end="$(host_cpu_ticks)"
  fake_cpu_end_usec="$(pid_cpu_usec "$FAKE_UPSTREAM_PID")"
  fake_cpu_end_at="$(now_float)"
  # Its peak resident set since it started, not the cell's: it is one
  # process for the whole sweep, so the figure only rises down the rows.
  fake_hwm="$(proc_mem "$FAKE_UPSTREAM_PID" VmHWM)"
  cpu_json="$(jq -n --arg start "$cpu_start_usec" --arg end "$LAST_PROXY_CPU_USEC" --arg start_at "$cpu_start_at" \
    --arg end_at "$LAST_PROXY_CPU_AT" --arg source "$PROXY_CPU_SOURCE" --argjson usec "$USEC_PER_SECOND" \
    --argjson host_busy "$(host_busy_percent "$host_cpu_start" "$host_cpu_end")" '
    (if $start == "" or $end == "" then null else {
      seconds: ((($end | tonumber) - ($start | tonumber)) / $usec),
      window: (($end_at | tonumber) - ($start_at | tonumber))
    } end) as $proxy
    | {
      proxy_cpu_seconds: ($proxy.seconds? // null),
      proxy_cpu_window_seconds: ($proxy.window? // null),
      proxy_cpu_cores_average: (if $proxy == null or $proxy.window <= 0 then null else $proxy.seconds / $proxy.window end),
      proxy_cpu_source: $source,
      host_cpu_busy_percent: $host_busy
    }')"

  # The reading after the callers: the counters' final values. A live proxy
  # must give one; a dead one leaves the last reading the samples took.
  metrics_source="last sample before the proxy exited"
  for _ in $(seq 1 "$FINAL_SCRAPE_ATTEMPTS"); do
    kill -0 "$PROXY_PID" 2>/dev/null || break
    if scrape "$CELL_DIR/metrics.new"; then
      mv "$CELL_DIR/metrics.new" "$CELL_DIR/metrics.last"
      metrics_source="after the callers"
      break
    fi
    sleep "$POLL_SECONDS"
  done
  if kill -0 "$PROXY_PID" 2>/dev/null; then
    [ "$metrics_source" = "after the callers" ] \
      || die "cell $label: the proxy is running but its metrics port $SATURATION_PROXY_METRICS_PORT did not answer in $FINAL_SCRAPE_ATTEMPTS attempts after the callers; see $proxy_log"
    sample_cell
  else
    proxy_died=true
  fi
  slots_after="$(metric_value "$CELL_DIR/metrics.last" "$PROXY_SLOTS_IN_USE_METRIC")"
  refused="$(metric_value "$CELL_DIR/metrics.last" "$PROXY_SLOTS_REFUSED_METRIC")"
  if [ -z "$slots_after" ] || [ -z "$refused" ]; then
    die "cell $label: the proxy's metrics carry no $PROXY_SLOTS_IN_USE_METRIC or no $PROXY_SLOTS_REFUSED_METRIC series; a name in this script no longer matches the proxy's"
  fi
  by_outcome="$(requests_by_outcome "$CELL_DIR/metrics.last")"
  [ "$(jq 'length' <<<"$by_outcome")" -gt 0 ] \
    || die "cell $label: the proxy's metrics carry no $PROXY_REQUESTS_METRIC series after the warm-up read; the name in this script no longer matches the proxy's"
  throttled="$(jq --arg key "$PROXY_OUTCOME_THROTTLED" '.[$key] // 0' <<<"$by_outcome")"

  stop_process "$PROXY_PID"
  PROXY_PID=""
  oom_kills=0
  group_peak=null
  if [ -n "$CELL_CGROUP" ]; then
    oom_kills="$(cgroup_oom_kills "$CELL_CGROUP")"
    group_peak="$(cgroup_peak "$CELL_CGROUP")"
    cgroup_remove "$CELL_CGROUP"
    CELL_CGROUP=""
  fi

  if [ "$oom_kills" -gt 0 ]; then
    outcome="proxy OOM-killed at its memory limit (exit $STOPPED_EXIT); the counters are its last sample"
  elif [ "$proxy_died" = true ]; then
    outcome="proxy exited during the cell (exit $STOPPED_EXIT); the counters are its last sample"
  else
    outcome="$OUTCOME_OK"
  fi
  if [ -n "$CELL_STOP_REASON" ] && [ "$proxy_died" = false ]; then outcome="$outcome; callers stopped early: $CELL_STOP_REASON"; fi
  # The smallest caller count that took the host under its floor, at any cap:
  # the sweep skips that many callers or more from here on.
  if [ "$host_memory_cut" = true ]; then
    if [ -z "$HOST_MEMORY_CUT_CALLERS" ] || [ "$callers" -lt "$HOST_MEMORY_CUT_CALLERS" ]; then HOST_MEMORY_CUT_CALLERS="$callers"; fi
  fi

  # What the callers counted: the generator's own result, or the CLI callers'
  # lines. A row carries one of the two and never both: they count different
  # things.
  results_json=null
  failure_sample=""
  if [ "$SATURATION_CALLER" = "$CALLER_GENERATOR" ]; then
    generator_result "$label" "$CELL_DIR" "$generator_log"
    if [ -n "$GENERATOR_NOTE" ]; then outcome="$outcome; $GENERATOR_NOTE"; fi
    caller_summary="generator exit $GENERATOR_EXIT $GENERATOR_JSON"
  else
    results_json="$(find "$CELL_DIR" -name 'caller-*.results' -exec cat {} + \
      | jq -R -s --arg ok "$CLASS_OK" --arg throttled "$CLASS_THROTTLED" --arg failed "$CLASS_FAILED" --arg cut_off "$CLASS_CUT_OFF" '
        [split("\n")[] | select(length > 0) | split(" ") | {list: .[0], exit_code: .[1], class: .[2]}] as $runs
        | def count(c): [$runs[] | select(.class == c)] | length;
        {
          runs: (count($ok) + count($throttled) + count($failed)),
          ok: count($ok),
          failures: (count($throttled) + count($failed)),
          throttled_after_retries: count($throttled),
          other_failures: count($failed),
          cut_off: count($cut_off),
          other_failure_exit_codes: ([$runs[] | select(.class == $failed) | .exit_code] | group_by(.) | map({key: .[0], value: length}) | from_entries)
        }')"
    failure_sample="$(find "$CELL_DIR" -name 'caller-*.failure' -size +0 | sort | head -n 1 || true)"
    if [ -n "$failure_sample" ]; then failure_sample="$(cat "$failure_sample")"; fi
    caller_summary="kubectl $(jq -c . <<<"$results_json")"
  fi

  row="$(jq -n -c --argjson cap "$cap" --argjson callers "$callers" \
    --argjson cell_seconds "$cell_seconds" --argjson peak_slots "$PEAK_SLOTS" --argjson capacity "$capacity" \
    --argjson refused "$refused" --argjson throttled "$throttled" --argjson by_outcome "$by_outcome" \
    --arg metrics_source "$metrics_source" --argjson samples_ok "$SAMPLES_OK" --argjson samples_failed "$SAMPLES_FAILED" \
    --argjson kubectl "$results_json" --arg failure_sample "$failure_sample" --argjson cpu "$cpu_json" \
    --arg caller "$SATURATION_CALLER" --arg generator_caller "$CALLER_GENERATOR" --argjson generator "$GENERATOR_JSON" \
    --argjson generator_exit "$GENERATOR_EXIT" --arg generator_log "$generator_log" \
    --argjson idle_rss "$idle_rss" --argjson peak_rss "$PEAK_RSS_BYTES" --argjson hwm "$LAST_HWM_BYTES" \
    --argjson cgroup_peak "$group_peak" --argjson oom_kills "$oom_kills" --argjson proxy_exit "$STOPPED_EXIT" \
    --argjson proxy_died "$proxy_died" --argjson min_available "$min_available" \
    --arg limit_mode "$LIMIT_MODE" --arg outcome "$outcome" --arg proxy_log "$proxy_log" \
    --arg upstream "$SATURATION_UPSTREAM" --arg fake_upstream "$UPSTREAM_FAKE" \
    --arg fake_cpu_start "$fake_cpu_start_usec" --arg fake_cpu_end "$fake_cpu_end_usec" \
    --arg fake_cpu_start_at "$fake_cpu_start_at" --arg fake_cpu_end_at "$fake_cpu_end_at" \
    --argjson fake_hwm "$fake_hwm" --arg fake_cpu_source "$CPU_SOURCE_PROC" --argjson usec "$USEC_PER_SECOND" \
    --arg generator_cpu "$LAST_GENERATOR_CPU_USEC" \
    '{
      cap: $cap, callers: $callers, skipped: false, outcome: $outcome, limit_mode: $limit_mode, cell_seconds: $cell_seconds,
      peak_slots_in_use: $peak_slots, slots_capacity: $capacity, slots_refused_total: $refused,
      throttled_responses: $throttled, requests_by_outcome: $by_outcome,
      metrics: {counters_read: $metrics_source, samples: $samples_ok, failed_samples: $samples_failed}
    } + (if $caller == $generator_caller
      then {generator: {exit_code: $generator_exit, log: $generator_log, result: $generator}}
      else {kubectl: ($kubectl + {other_failure_sample: $failure_sample})} end) + {
      proxy: {
        idle_vm_rss_bytes: $idle_rss, peak_vm_rss_bytes: (if $peak_rss > 0 then $peak_rss else null end), vm_hwm_bytes: $hwm,
        cgroup_peak_bytes: $cgroup_peak, oom_kills: $oom_kills, exit_code: $proxy_exit, exited_during_cell: $proxy_died, log: $proxy_log
      },
      cpu: $cpu,
      host_mem_available_min_bytes: $min_available
    } + (if $upstream == $fake_upstream then (
      (($fake_cpu_end_at | tonumber) - ($fake_cpu_start_at | tonumber)) as $window
      | (if $fake_cpu_start == "" or $fake_cpu_end == "" then null
        else (($fake_cpu_end | tonumber) - ($fake_cpu_start | tonumber)) / $usec end) as $fake_seconds
      | (if $generator_cpu == "" then null else ($generator_cpu | tonumber) / $usec end) as $generator_seconds
      | {
        upstream: {
          cpu_seconds: $fake_seconds, cpu_window_seconds: $window,
          cpu_cores_average: (if $fake_seconds == null or $window <= 0 then null else $fake_seconds / $window end),
          cpu_source: $fake_cpu_source, vm_hwm_since_start_bytes: $fake_hwm
        },
        caller_cpu: {
          cpu_seconds: $generator_seconds, cpu_window_seconds: $window,
          cpu_cores_average: (if $generator_seconds == null or $window <= 0 then null else $generator_seconds / $window end),
          cpu_source: $fake_cpu_source, read_at: "the last sample before the generator exited"
        }
      }) else {} end)')"
  append_row "$row"
  # The cell has its row: from here it is not the cell that was running.
  RUNNING_CELL=""
  log "cell $label: $outcome; peak $PEAK_SLOTS of $capacity slots, $refused refusals, $caller_summary"
  rm -rf "$CELL_DIR"
  CELL_DIR=""
}

# skip_cell CAP CALLERS REASON: a row for a cell that was not run.
skip_cell() {
  local row
  log "cell cap$1-n$2: skipped: $3"
  row="$(jq -n -c --argjson cap "$1" --argjson callers "$2" --arg outcome "skipped: $3" --arg limit_mode "$LIMIT_MODE" \
    '{cap: $cap, callers: $callers, skipped: true, outcome: $outcome, limit_mode: $limit_mode}')"
  append_row "$row"
}

# ─── Arguments ───────────────────────────────────────────────────────────────
[ $# -ge 1 ] || { usage >&2; exit 2; }
case "$1" in -h|--help) usage; exit 0 ;; esac
[ $# -eq 2 ] || { usage >&2; exit 2; }
NAME="$1"
if [ -f "$2" ]; then PROFILE_FILE="$2"; else PROFILE_FILE="$PROFILES_DIR/$2.json"; fi
[ -f "$PROFILE_FILE" ] || die "profile $2 is neither a file nor $PROFILES_DIR/$2.json"
PROFILE_NAME="$(basename "$PROFILE_FILE" .json)"

need kubectl jq curl openssl awk date mktemp timeout pgrep pkill find seq
[ -n "$SATURATION_SKIP_BUILD" ] || need go

SWEEP="$SATURATION_SWEEP"
if [ -z "$SWEEP" ]; then
  if [ "$PROFILE_NAME" = "$SMALL_SWEEP_PROFILE" ]; then SWEEP="$SWEEP_SMALL"; else SWEEP="$SWEEP_FULL"; fi
fi
case "$SWEEP" in
  "$SWEEP_SMALL") CAPS="$SMALL_CAPS"; CALLERS="$SMALL_CALLERS" ;;
  "$SWEEP_FULL") CAPS="$FULL_CAPS"; CALLERS="$FULL_CALLERS" ;;
  *) die "SATURATION_SWEEP=$SWEEP must be $SWEEP_SMALL or $SWEEP_FULL" ;;
esac
if [ -n "$SATURATION_CAPS" ]; then CAPS="$SATURATION_CAPS"; fi
if [ -n "$SATURATION_CALLERS" ]; then CALLERS="$SATURATION_CALLERS"; fi
read -ra CAP_LIST <<<"$CAPS"
read -ra CALLER_LIST <<<"$CALLERS"
[ "${#CAP_LIST[@]}" -gt 0 ] || die "SATURATION_CAPS names no cap"
[ "${#CALLER_LIST[@]}" -gt 0 ] || die "SATURATION_CALLERS names no caller count"
for value in "${CAP_LIST[@]}"; do
  [[ "$value" =~ $POSITIVE_INT_PATTERN ]] || die "cap '$value' in '$CAPS' is not a positive integer (0, no cap, has no capacity to measure)"
done
for value in "${CALLER_LIST[@]}"; do
  [[ "$value" =~ $POSITIVE_INT_PATTERN ]] || die "caller count '$value' in '$CALLERS' is not a positive integer"
done
# From here on the lists are the arrays' contents, one space apart: the
# environment may carry tabs or doubled, leading or trailing spaces, which
# `read` drops and a later split on " " would not. The JSON arrays are built
# now, from the arrays, so a list that cannot be recorded fails before the
# sweep and not after it.
CAPS="${CAP_LIST[*]}"
CALLERS="${CALLER_LIST[*]}"
CAPS_JSON="$(printf '%s\n' "${CAP_LIST[@]}" | jq -s -c .)"
CALLERS_JSON="$(printf '%s\n' "${CALLER_LIST[@]}" | jq -s -c .)"
for int_var in SATURATION_CELL_SECONDS SATURATION_GRACE_SECONDS SATURATION_MEMORY_LIMIT_BYTES SATURATION_HOST_MEMORY_FLOOR_BYTES \
  SATURATION_PROXY_PORT SATURATION_PROXY_METRICS_PORT SATURATION_FAKE_UPSTREAM_PORT; do
  [[ "${!int_var}" =~ $POSITIVE_INT_PATTERN ]] || die "$int_var=${!int_var} must be a positive integer"
done
case "$SATURATION_DISTINCT_REQUESTS" in
  0|1) ;;
  *) die "SATURATION_DISTINCT_REQUESTS=$SATURATION_DISTINCT_REQUESTS must be 0 or 1" ;;
esac
case "$SATURATION_CALLER" in
  "$CALLER_KUBECTL"|"$CALLER_GENERATOR") ;;
  *) die "SATURATION_CALLER=$SATURATION_CALLER must be $CALLER_GENERATOR or $CALLER_KUBECTL" ;;
esac
case "$SATURATION_UPSTREAM" in
  "$UPSTREAM_KWOK"|"$UPSTREAM_FAKE") ;;
  *) die "SATURATION_UPSTREAM=$SATURATION_UPSTREAM must be $UPSTREAM_KWOK or $UPSTREAM_FAKE" ;;
esac
# The CLI has not been run against the fake upstream, and behind it this
# script's own reads are `curl` requests where a CLI sweep's are CLI reads.
if [ "$SATURATION_UPSTREAM" = "$UPSTREAM_FAKE" ] && [ "$SATURATION_CALLER" = "$CALLER_KUBECTL" ]; then
  die "SATURATION_UPSTREAM=$UPSTREAM_FAKE cannot be combined with the $CALLER_KUBECTL caller: no sweep has run the CLI against the fake upstream, and the reads this script makes itself behind it are not the CLI. Set SATURATION_CALLER to $CALLER_GENERATOR, or SATURATION_UPSTREAM to $UPSTREAM_KWOK."
fi
# The reads: the whole value is checked before anything splits it, then each
# name is a key of READ_PATHS, and the Secret read has the upstream and the
# profile that serve it and a proxy that redacts. READ_LIST is what every
# reader of the reads iterates from here on.
[[ "$READ_NAMES" =~ $READ_NAMES_PATTERN ]] || die "SATURATION_READS must be read names separated by spaces, of: $DEFAULT_READ_NAMES $FAKE_ONLY_READ"
read -ra READ_LIST <<<"$READ_NAMES"
[ "${#READ_LIST[@]}" -gt 0 ] || die "SATURATION_READS names no read"
REDACT_SETTING="${!PROXY_REDACT_ENV:-}"
for value in "${READ_LIST[@]}"; do
  [ -n "${READ_PATHS[$value]:-}" ] || die "read '$value' in SATURATION_READS is not one of: $DEFAULT_READ_NAMES $FAKE_ONLY_READ"
  [ "$value" = "$FAKE_ONLY_READ" ] || continue
  if [[ "${REDACT_SETTING,,}" =~ $PROXY_REDACT_OFF_PATTERN ]]; then
    die "the $FAKE_ONLY_READ read measures the proxy's Secret redaction, and $PROXY_REDACT_ENV=$REDACT_SETTING in this environment turns it off in the proxy started here; unset it"
  fi
  [ "$SATURATION_UPSTREAM" = "$UPSTREAM_FAKE" ] || die "the $FAKE_ONLY_READ read needs the $UPSTREAM_FAKE upstream: the seeder creates no Secrets in a kwok cluster"
  jq -e --arg key "$FAKE_ONLY_READ" '.[$key] | type == "number" and . > 0 and . == floor' "$PROFILE_FILE" >/dev/null \
    || die "the $FAKE_ONLY_READ read needs a profile that sets '$FAKE_ONLY_READ' above zero, and $PROFILE_FILE does not; $PROFILES_DIR/fake/ has one"
done
case "$SATURATION_MEMORY_LIMIT_MODE" in
  "$MODE_AUTO"|"$MODE_CGROUP"|"$MODE_NONE") ;;
  *) die "SATURATION_MEMORY_LIMIT_MODE=$SATURATION_MEMORY_LIMIT_MODE must be $MODE_AUTO, $MODE_CGROUP or $MODE_NONE" ;;
esac

CELL_COUNT=$(( ${#CAP_LIST[@]} * ${#CALLER_LIST[@]} ))
# The generator ends with the cell: the grace is spent only by one that does not.
if [ "$SATURATION_CALLER" = "$CALLER_GENERATOR" ]; then
  CELL_BUDGET_SECONDS=$(( SATURATION_CELL_SECONDS + CELL_OVERHEAD_SECONDS ))
  CELL_BUDGET_DESCRIPTION="${SATURATION_CELL_SECONDS}s of one $GENERATOR_BINARY, a worker per caller"
else
  CELL_BUDGET_SECONDS=$(( SATURATION_CELL_SECONDS + SATURATION_GRACE_SECONDS + CELL_OVERHEAD_SECONDS ))
  CELL_BUDGET_DESCRIPTION="${SATURATION_CELL_SECONDS}s of callers + up to ${SATURATION_GRACE_SECONDS}s for reads in flight"
fi
EXPECTED_SECONDS=$(( CELL_COUNT * CELL_BUDGET_SECONDS ))
[ "$EXPECTED_SECONDS" -lt "$TOKEN_DURATION_SECONDS" ] \
  || die "the sweep is estimated at ${EXPECTED_SECONDS}s, and the proxy's token lasts ${TOKEN_DURATION_SECONDS}s; run fewer cells or shorter ones"

# What is behind the proxy: how the script names it, the proxy's flags for
# it, where the run's files go, and the bound of the script's own reads
# through the proxy (warm_up, calibration_read).
if [ "$SATURATION_UPSTREAM" = "$UPSTREAM_FAKE" ]; then
  # No cluster is asked for anything: NAME is a label. The proxy gets a
  # static upstream, plain HTTP on loopback, and no kubeconfig, CA or token
  # for it; its certificate goes where a cluster's files would.
  UPSTREAM_DESCRIPTION="a fake upstream (run label $NAME)"
  STATE_DIR="$KWOK_STATE_DIR"
  PROXY_UPSTREAM_FLAGS=("--$PROXY_UPSTREAM_URL_FLAG=$FAKE_UPSTREAM_URL")
  WARMUP_BOUND_SECONDS="$FAKE_READ_TIMEOUT_SECONDS"
else
  UPSTREAM_DESCRIPTION="kwok cluster $NAME"
  KC="$("$CLUSTER_SCRIPT" kubeconfig "$NAME")"
  CA="$("$CLUSTER_SCRIPT" ca "$NAME")"
  SERVER="$("$CLUSTER_SCRIPT" server "$NAME")"
  # The context is whatever kwokctl wrote into the kubeconfig, asked rather than assumed.
  CTX="$(kubectl config current-context --kubeconfig "$KC")"
  # The per-cluster files go beside the kubeconfig kwok-cluster.sh resolved, so
  # `down NAME` finds them whatever either script's state directory default is.
  STATE_DIR="$(dirname "$KC")"
  # NAME.<what>: kwok-cluster.sh down removes NAME.* and cluster names carry no dot.
  PROXY_TOKEN_FILE="$STATE_DIR/$NAME.$RECORD_PREFIX.token"
  PROXY_UPSTREAM_FLAGS=(--kube-api-server="$SERVER" --kube-ca-file="$CA" --kube-token-file="$PROXY_TOKEN_FILE")
  WARMUP_BOUND_SECONDS="$SATURATION_CELL_SECONDS"
fi

mkdir -p "$SATURATION_OUT_DIR" "$SATURATION_BIN_DIR" "$STATE_DIR"
TMP_DIR="$(mktemp -d)"
STARTED_AT="$(now_iso)"
STARTED_SECONDS="$(now_seconds)"
RUN_STEM="$SATURATION_OUT_DIR/$RECORD_PREFIX-$PROFILE_NAME-$(date -u +%Y%m%dT%H%M%SZ)"
RESULT_FILE="$RUN_STEM.json"
TABLE_FILE="$RUN_STEM.md"
ROWS_FILE="$RUN_STEM$ROWS_FILE_SUFFIX"
PROXY_BIN="$SATURATION_BIN_DIR/$PROXY_BINARY"
GENERATOR_BIN="$SATURATION_BIN_DIR/$GENERATOR_BINARY"
FAKE_UPSTREAM_BIN="$SATURATION_BIN_DIR/$FAKE_UPSTREAM_BINARY"
FAKE_UPSTREAM_LOG="$RUN_STEM$FAKE_UPSTREAM_LOG_SUFFIX"
# NAME.<what>, as the token above: kwok-cluster.sh down removes NAME.*.
PROXY_CERT="$STATE_DIR/$NAME.$RECORD_PREFIX.crt"
PROXY_KEY="$STATE_DIR/$NAME.$RECORD_PREFIX.key"
CALLER_KUBECONFIG="$STATE_DIR/$NAME.$RECORD_PREFIX.kubeconfig"
PROXY_HEALTHZ_URL="https://$LOOPBACK:$SATURATION_PROXY_PORT$PROXY_HEALTHZ_PATH"
# The proxy as both callers address it: the server of the CLI's kubeconfig,
# and the generator's base URL.
PROXY_BASE_URL="https://$LOOPBACK:$SATURATION_PROXY_PORT$PROXY_CLUSTER_ROUTE_PREFIX$PROXY_CLUSTER_ID"
PROXY_GOMEMLIMIT_BYTES=$(( SATURATION_MEMORY_LIMIT_BYTES * GOMEMLIMIT_PERCENT / PERCENT_DIVISOR ))
read -ra WARMUP_READ <<<"$WARMUP_ARGS"
CLOCK_TICKS="$(getconf "$CLOCK_TICK_CONF" 2>/dev/null || true)"
[[ "$CLOCK_TICKS" =~ $POSITIVE_INT_PATTERN ]] || CLOCK_TICKS="$DEFAULT_CLOCK_TICKS"

log "sweep '$SWEEP' on $UPSTREAM_DESCRIPTION (profile $PROFILE_NAME): caps [$CAPS] x callers [$CALLERS] = $CELL_COUNT cells"
log "callers: $SATURATION_CALLER"
log "upstream: $SATURATION_UPSTREAM"
log "each cell: $CELL_BUDGET_DESCRIPTION + about ${CELL_OVERHEAD_SECONDS}s of start and stop = about ${CELL_BUDGET_SECONDS}s"
log "estimated total: about ${EXPECTED_SECONDS}s ($(( (EXPECTED_SECONDS + SECONDS_PER_MINUTE - 1) / SECONDS_PER_MINUTE )) minutes); an estimate, not a bound"
log "each caller reads, in order: $(for read_name in "${READ_LIST[@]}"; do read_path "$read_name" "<caller>"; done | tr '\n' ' ')"

# ─── 1. The memory limit mode ────────────────────────────────────────────────
LIMIT_MODE="$SATURATION_MEMORY_LIMIT_MODE"
LIMIT_NOTE=""
if [ "$LIMIT_MODE" != "$MODE_NONE" ]; then
  if cgroup_probe; then
    LIMIT_MODE="$MODE_CGROUP"
  elif [ "$LIMIT_MODE" = "$MODE_CGROUP" ]; then
    die "SATURATION_MEMORY_LIMIT_MODE=$MODE_CGROUP, and a memory-limited cgroup cannot be made here: $CGROUP_UNAVAILABLE_REASON"
  else
    LIMIT_MODE="$MODE_NONE"
    LIMIT_NOTE="no memory-limited cgroup could be made: $CGROUP_UNAVAILABLE_REASON"
    warn "$LIMIT_NOTE"
  fi
fi
if [ "$LIMIT_MODE" = "$MODE_CGROUP" ]; then
  LIMIT_DESCRIPTION="cgroup: each cell's proxy runs alone in a cgroup v2 group with $CGROUP_MEMORY_MAX_FILE=$SATURATION_MEMORY_LIMIT_BYTES and no swap, GOMEMLIMIT=$PROXY_GOMEMLIMIT_BYTES (${GOMEMLIMIT_PERCENT}% of the limit)"
else
  LIMIT_DESCRIPTION="none: no memory limit and no GOMEMLIMIT on the proxy; peaks are reported beside the limit of $SATURATION_MEMORY_LIMIT_BYTES bytes, not held to it${LIMIT_NOTE:+ ($LIMIT_NOTE)}"
fi
log "memory limit mode: $LIMIT_DESCRIPTION"

# ─── 2. Build ────────────────────────────────────────────────────────────────
if [ -n "$SATURATION_SKIP_BUILD" ]; then
  [ -x "$PROXY_BIN" ] || die "SATURATION_SKIP_BUILD is set but $PROXY_BIN is missing"
  log "reusing $PROXY_BIN"
else
  log "building $PROXY_BINARY into $SATURATION_BIN_DIR"
  (cd "$PROXY_MODULE_DIR" && CGO_ENABLED=0 go build -o "$PROXY_BIN" "$PROXY_PACKAGE") || die "$PROXY_BINARY did not build"
fi
# The generator, once, as the proxy is: only a sweep whose caller it is needs it.
if [ "$SATURATION_CALLER" = "$CALLER_GENERATOR" ]; then
  if [ -n "$SATURATION_SKIP_BUILD" ]; then
    [ -x "$GENERATOR_BIN" ] || die "SATURATION_SKIP_BUILD is set but $GENERATOR_BIN is missing"
    log "reusing $GENERATOR_BIN"
  else
    log "building $GENERATOR_BINARY into $SATURATION_BIN_DIR"
    (cd "$GENERATOR_MODULE_DIR" && CGO_ENABLED=0 go build -o "$GENERATOR_BIN" "$GENERATOR_PACKAGE") || die "$GENERATOR_BINARY did not build"
  fi
fi
# The fake upstream, built the same way and started here, once: no record is
# owed yet, so one that does not start ends the run with its reason and
# nothing else. The exit trap stops it.
if [ "$SATURATION_UPSTREAM" = "$UPSTREAM_FAKE" ]; then
  if [ -n "$SATURATION_SKIP_BUILD" ]; then
    [ -x "$FAKE_UPSTREAM_BIN" ] || die "SATURATION_SKIP_BUILD is set but $FAKE_UPSTREAM_BIN is missing"
    log "reusing $FAKE_UPSTREAM_BIN"
  else
    log "building $FAKE_UPSTREAM_BINARY into $SATURATION_BIN_DIR"
    (cd "$FAKE_UPSTREAM_MODULE_DIR" && CGO_ENABLED=0 go build -o "$FAKE_UPSTREAM_BIN" "$FAKE_UPSTREAM_PACKAGE") || die "$FAKE_UPSTREAM_BINARY did not build"
  fi
  log "starting $FAKE_UPSTREAM_BINARY on $FAKE_UPSTREAM_URL with the counts of $PROFILE_FILE (log $FAKE_UPSTREAM_LOG)"
  start_fake_upstream "$FAKE_UPSTREAM_LOG"
  wait_fake_upstream_serving "$FAKE_UPSTREAM_LOG"
  kill -0 "$FAKE_UPSTREAM_PID" 2>/dev/null || die "$FAKE_UPSTREAM_BINARY printed its serving line and then exited; see $FAKE_UPSTREAM_LOG"
fi

# ─── 3. The proxy's identity and the caller's kubeconfig ─────────────────────
# The ServiceAccount the proxy reads the cluster as, its RBAC and its token:
# for a KWOK cluster only. The fake upstream asks for no identity, and there
# is no cluster to make one in.
if [ "$SATURATION_UPSTREAM" = "$UPSTREAM_KWOK" ]; then
  log "proxy identities in namespace $RBAC_NAMESPACE"
  kc_admin create serviceaccount "$PROXY_SA" -n "$RBAC_NAMESPACE" --dry-run=client -o yaml | kc_admin apply -f -
  kc_admin create clusterrolebinding "$PROXY_VIEW_BINDING" --clusterrole="$VIEW_CLUSTERROLE" \
    --serviceaccount="$RBAC_NAMESPACE:$PROXY_SA" --dry-run=client -o yaml | kc_admin apply -f -
  kc_admin create clusterrole "$PROXY_NODES_ROLE" --verb="$PROXY_NODES_VERBS" --resource="$PROXY_NODES_RESOURCE" \
    --dry-run=client -o yaml | kc_admin apply -f -
  kc_admin create clusterrolebinding "$PROXY_NODES_BINDING" --clusterrole="$PROXY_NODES_ROLE" \
    --serviceaccount="$RBAC_NAMESPACE:$PROXY_SA" --dry-run=client -o yaml | kc_admin apply -f -
  (
    umask 077
    kc_admin create token "$PROXY_SA" -n "$RBAC_NAMESPACE" --duration "${TOKEN_DURATION_SECONDS}s" >"$PROXY_TOKEN_FILE"
  )
fi
# The proxy's own certificate, and the kubeconfig a CLI caller reads through
# it, whatever is behind the proxy.
(
  umask 077
  openssl req -x509 -newkey ec -pkeyopt "ec_paramgen_curve:$PROXY_CERT_CURVE" -nodes -days "$PROXY_CERT_DAYS" \
    -subj "$PROXY_CERT_SUBJECT" -addext "$PROXY_CERT_SAN" -keyout "$PROXY_KEY" -out "$PROXY_CERT" 2>/dev/null
)
cat >"$CALLER_KUBECONFIG" <<EOF
apiVersion: v1
kind: Config
clusters:
- name: $PROXY_CONTEXT
  cluster:
    server: $PROXY_BASE_URL
    certificate-authority: $PROXY_CERT
contexts:
- name: $PROXY_CONTEXT
  context: {cluster: $PROXY_CONTEXT, user: $CALLER_NAME}
current-context: $PROXY_CONTEXT
users:
- name: $CALLER_NAME
  user:
    token: $CALLER_PLACEHOLDER_TOKEN
EOF

# ─── 4. The sweep ────────────────────────────────────────────────────────────
# From here the exit trap owes a record for whatever rows the file holds.
: >"$ROWS_FILE"
RECORD_OWED=true
run_calibration "${CAP_LIST[0]}"
for cap in "${CAP_LIST[@]}"; do
  for callers in "${CALLER_LIST[@]}"; do
    # What the callers themselves hold is the same at every cap: a caller
    # count that ran the host out of memory once would again, and each try
    # risks the kernel killing something that is not a caller.
    if [ -n "$HOST_MEMORY_CUT_CALLERS" ] && [ "$callers" -ge "$HOST_MEMORY_CUT_CALLERS" ]; then
      skip_cell "$cap" "$callers" "$HOST_MEMORY_CUT_CALLERS callers already took the host under its memory floor"
      continue
    fi
    run_cell "$cap" "$callers"
  done
done

# ─── 5. Record ───────────────────────────────────────────────────────────────
# The exit trap goes on owing the record, then the table, until each is in
# place, so a signal that arrives here still leaves both. A failure here is
# reported here and not tried again by the trap.
if ! record_sweep ""; then
  RECORD_OWED=false
  die "the record could not be built; the sweep's rows are in $ROWS_FILE"
fi
if ! write_summary; then
  TABLE_OWED=false
  die "the table could not be built from $RESULT_FILE, which stays"
fi
log "wrote $RESULT_FILE and $TABLE_FILE after $(( $(now_seconds) - STARTED_SECONDS ))s"
