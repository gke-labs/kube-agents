#!/usr/bin/env bash
# ==============================================================================
# Shared Prow CI Environment Configuration
# ==============================================================================
# Centralizes common variables sourced by ci-deploy.sh, ci-eval-pr.sh, and ci-teardown.sh.
# ==============================================================================

# gke_dns_endpoint_flag, so every CI get-credentials picks the same endpoint the
# installer would. Only this helper is pulled in, not scripts/installer/common.sh,
# whose state file and print_* helpers CI has no use for.
# shellcheck source=scripts/installer/gke_dns_endpoint.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../scripts/installer" && pwd)/gke_dns_endpoint.sh"

# TODO(boskos): Once oss-test-infra#2655 merges and deploys Boskos project leasing,
# consider failing closed if JOB_NAME is set and PROJECT_ID is unset.
export PROJECT_ID="${PROJECT_ID:-kube-agents-evals}"
export GCP_PROJECT_ID="${PROJECT_ID}"
export REGION="${REGION:-us-central1}"

export HOST_CLUSTER_NAME="platform-agent-host"
export CLUSTER_NAME="${HOST_CLUSTER_NAME}"
# GKE_CLUSTER_NAME (the per-run task cluster devops-bench provisions) is set by
# ci-eval-pr.sh, derived from the Prow BUILD_ID so concurrent runs never share
# a name. Deploy and teardown never touch a task cluster, so it is not set here.

export TARGET_NAMESPACE="kubeagents-system"
export NAMESPACE="${TARGET_NAMESPACE}"
export PR_ID="${PULL_NUMBER:-local}"

# ─── Helm Bootstrap ──────────────────────────────────────────────────────────
# The Prow job image carries gcloud, kubectl, and go, but no helm — and
# ci-deploy.sh / ci-teardown.sh drive the kube-agents chart with it, and the
# nightly pre-record check (_replay_prerecord_check, in ci-eval-pr.sh's own
# process) reads the release with it. Install a checksum-pinned binary when the
# image has none; a machine that already has helm on PATH (a developer laptop, a
# GitHub runner) is left alone.
HELM_VERSION="v3.21.4"
HELM_SHA256_LINUX_AMD64="61f88ab166748cb19604d7884cb100ae9ccb13804ddeb98e08af167eacbb6a14"
HELM_SHA256_LINUX_ARM64="b54c04b4e0b2540bbdc08c17a121dab70e9a2ed0de5705528fec68a5fd3b85a7"
# get.helm.sh has bad seconds, and a failed transfer here fails a Prow job that
# had nothing to do with helm.
readonly HELM_DOWNLOAD_RETRIES=5
# Bounds on each helm download attempt (curl applies them per try): the
# pre-record check calls ensure_helm outside its own timeout, so a stalled
# connection must not hold the nightly.
readonly HELM_DOWNLOAD_CONNECT_TIMEOUT=20
readonly HELM_DOWNLOAD_MAX_SECONDS=120

# ─── Cluster credentials ─────────────────────────────────────────────────────
# get_cluster_credentials retries `gcloud container clusters get-credentials`
# when the GKE API answers 503. One such answer used to fail a presubmit run
# at its auth step, before any build or test. The call only writes a kubeconfig
# entry, so a repeat is safe. The delay grows by one step per attempt: four
# attempts wait 5s, 10s and 15s, 30 seconds in all.
readonly GKE_GET_CREDENTIALS_ATTEMPTS=4
readonly GKE_GET_CREDENTIALS_RETRY_DELAY_SECONDS=5
# What a 503 looks like on gcloud's stderr: "ResponseError: code=503,
# message=The service is currently unavailable.", or the UNAVAILABLE status
# name. Any other failure is returned on the first attempt.
readonly GKE_GET_CREDENTIALS_UNAVAILABLE_RE='code=503|UNAVAILABLE|service is currently unavailable'

# ─── Gateway log capture ─────────────────────────────────────────────────────
# collect_gateway_log keeps the tail of the platform-agent-gateway log as an
# artifact of every eval run, green ones included. The failure-only dump used
# to be the only capture, so a passing nightly whose repetitions ran to the
# delegation ceiling left no record of what the dispatcher and the workers
# were doing (429 storms and a stuck dispatcher both live only in this log).
# Bounded twice: kubectl's line tail, then a byte cap on what is written. At
# the ~110 bytes/line a nightly's gateway log runs, the line tail is about
# 2 MB per run; the byte cap is the belt for a log with long lines.
readonly GATEWAY_LOG_TAIL_LINES=20000
readonly GATEWAY_LOG_MAX_BYTES=$((8 * 1024 * 1024))

# ─── Credential-proxy capture ────────────────────────────────────────────────
# collect_credential_proxy_evidence keeps two artifacts of every eval run,
# green ones included: the broker's log tail (envoy-credential-proxy.log, the
# name the failure dump always used) and one scrape of its Prometheus
# listener (credential-proxy-metrics.prom). It also hands that tail to
# keep_credential_proxy_event_lines, which has an artifact of its own. The log used to be taken by the
# failure dump alone, so a green run kept no record of the broker's admission
# queue, and nothing in the job read the listener (the chart's PodMonitoring
# and the operator's usage poller do, on an install that has them): the queue
# a presubmit run built up was visible only on a run that also failed. The
# scrape holds the
# admission-wait histogram, the refusal counter and the slot and budget
# gauges as the run left them. Taken with `kubectl exec` into the broker
# container rather than through a port-forward: the listener binds the
# container's own port, which the collector's pod network does not reach
# without a tunnel, and the container's python reads the port from the env
# the operator sets (CREDENTIAL_PROXY_METRICS_PORT), so no copy of it lives
# here. Bounded like the gateway log: kubectl's line tail (at 2000 lines a
# six-hour run came back clipped to its last minutes), then a byte cap. The
# exec is bounded by `timeout` where the runner has one: kubectl's
# --request-timeout governs plain API calls and not the exec upgrade, so a
# wedged node tunnel would otherwise hold the EXIT trap.
readonly CREDENTIAL_PROXY_LOG_TAIL_LINES=20000
readonly CREDENTIAL_PROXY_LOG_MAX_BYTES=$((8 * 1024 * 1024))
readonly CREDENTIAL_PROXY_LOG_ARTIFACT="envoy-credential-proxy.log"
readonly CREDENTIAL_PROXY_METRICS_ARTIFACT="credential-proxy-metrics.prom"
readonly CREDENTIAL_PROXY_DEPLOYMENT="deployment/platform-agent-credential-proxy"
readonly CREDENTIAL_PROXY_CONTAINER="envoy-credential-proxy"
readonly CREDENTIAL_PROXY_REQUEST_TIMEOUT="20s"
readonly CREDENTIAL_PROXY_SCRAPE_BOUND_SECONDS=30
# timeout(1)'s own status for a command it had to stop. It prints nothing
# when it does, and kubectl writes nothing on TERM, so the collector appends
# the note the artifact would otherwise lack.
readonly CREDENTIAL_PROXY_SCRAPE_TIMEOUT_STATUS=124
# The scrape, run by the image's `python3` (the proxy image carries one for
# the Cloud SDK; the broker's own venv interpreter is not on PATH and is not
# needed, the program is stdlib only). One line, so a test that lifts the
# readonly constants line by line gets all of it. A missing port variable or
# a listener that is not up prints its error into the artifact, which then
# says why it holds no series.
readonly CREDENTIAL_PROXY_METRICS_SCRAPE='import os, sys, urllib.request; port = os.environ["CREDENTIAL_PROXY_METRICS_PORT"]; sys.stdout.write(urllib.request.urlopen("http://127.0.0.1:%s/metrics" % port, timeout=10).read().decode())'
# The per-repetition rate-limit extract's (extract_rep_forge_rate_limits below
# says what each is for).
readonly CREDENTIAL_PROXY_RATE_LIMIT_FILE="credential-proxy-rate-limits.json"
readonly CREDENTIAL_PROXY_RATE_LIMIT_MARKER="API rate limit exceeded for installation"
readonly CREDENTIAL_PROXY_RATE_LIMIT_MAX=200
readonly CREDENTIAL_PROXY_RATE_LIMIT_BOUND_SECONDS=60
readonly CREDENTIAL_PROXY_RATE_LIMIT_LOOKBACK_SECONDS=300
readonly CREDENTIAL_PROXY_RATE_LIMIT_MAX_BYTES=$((64 * 1024 * 1024))
# The broker lines a run keeps whole, from each read of its log
# (keep_credential_proxy_event_lines below says how): the artifact, the JSON
# field that names a line's event and the one event kept, as the broker writes
# them (PROFILE_WRITE_EVENT_FIELD and PROFILE_VCS_WRITE_EVENT in
# agents/platform/scripts/credential_proxy.py), and the most lines the
# artifact takes.
readonly CREDENTIAL_PROXY_EVENT_LINES_ARTIFACT="credential-proxy-event-lines.jsonl"
readonly CREDENTIAL_PROXY_EVENT_FIELD="event_type"
readonly CREDENTIAL_PROXY_KEPT_EVENT="profile_vcs_write"
readonly CREDENTIAL_PROXY_EVENT_LINES_MAX=5000

# ─── LiteLLM log capture ─────────────────────────────────────────────────────
# collect_litellm_log keeps the inference gateway's log as an artifact of
# every eval run, green ones included, as litellm.log. It used to be taken
# only by the failure dump, so a green run kept no record of the gateway's
# hooks: the thinking-replay hook's per-request "thinking replay: dropped N"
# line, and the cache-marker hook's "cache markers: dropped N", are the only
# sign either touched the run's traffic. The 429s, Workload Identity
# token fetches and Vertex 403/404s the failure dump took it for are here too.
# Every replica: the chart runs two, each serving its own share of requests,
# and `logs deployment/...` reads one of them. Bounded like the gateway log:
# kubectl's line tail, which it applies per pod (at 1000 lines a six-hour run
# came back clipped to its last minutes), then a byte cap on the whole file,
# twice the gateway log's for the chart's two replicas. kubectl prints the
# pods one after another, so a file over the cap loses the first pod's oldest
# lines first. Two full line tails fit under it at up to ~400 bytes a line,
# so the cap is the belt for a log with long lines.
readonly LITELLM_LOG_TAIL_LINES=20000
readonly LITELLM_LOG_MAX_BYTES=$((16 * 1024 * 1024))
readonly LITELLM_LOG_ARTIFACT="litellm.log"
# The existence check gives up after this, so an unreachable cluster costs
# the trap seconds rather than a hang inside the deadline's grace. The log
# read itself is unbounded, like the gateway log's: a timeout there would cut
# a large read short.
readonly LITELLM_LOG_REQUEST_TIMEOUT="30s"
# The Deployment that says LiteLLM is installed at all, and the pod label and
# container its pods carry; the chart and the kustomize base render the same
# three (charts/kube-agents/templates/litellm.yaml). The selector leaves out
# the shadow-mode replay proxy, which also carries app: litellm (its lines
# belong in the private bucket, never in these public artifacts; the
# REPLAY_SHADOW_ block below); a pod without the role label still matches.
readonly LITELLM_LOG_DEPLOYMENT="deployment/litellm"
readonly LITELLM_LOG_POD_SELECTOR="app=litellm,kubeagents.x-k8s.io/inference-role!=replay-shadow"
readonly LITELLM_LOG_CONTAINER="litellm-container"

# ─── Agent pod diagnostics ───────────────────────────────────────────────────
# collect_agent_pod_diagnostics keeps, on every eval run, what says why a pod
# in the install was replaced or a container restarted mid-run: the Hermes
# bridge sidecar's log (the executor), the previous
# instance of the agent and bridge containers, each pod's restart counts and
# last termination, and the namespace's events. The gateway log alone cannot:
# a replaced pod starts a fresh log, so a green run whose repetitions ended
# "bridge-shutdown" kept no record of whether it was an OOM kill, an eviction
# or a rollout. Same bounds as the gateway log: a line tail, then a byte cap.
#
# The snapshot runs at exit, hours after an early repetition: events have
# aged out by then (the apiserver keeps them an hour), and `logs --previous`
# reads the current pod, so a replaced pod's containers are gone with it. So
# start_agent_pod_watch, started once the eval knows its host cluster, streams
# pod changes and events to a scratch file for the eval's lifetime, and the
# snapshot stops it and keeps the tail. What no capture here recovers is the
# log of a container in a pod that has since been deleted.
readonly AGENT_DIAG_LOG_TAIL_LINES=20000
readonly AGENT_DIAG_LOG_MAX_BYTES=$((8 * 1024 * 1024))
# Events are one line each; the namespace's whole retained window fits.
readonly AGENT_DIAG_EVENTS_TAIL_LINES=5000
# The agent's own container, and the bridge sidecar the operator renders
# beside it (hack/ci-deploy.sh's BRIDGE_SIDECAR_NAME).
# Named apart from that constant because ci-deploy.sh sources this file and
# both are readonly.
readonly AGENT_DIAG_AGENT_CONTAINER="platform-agent"
readonly AGENT_DIAG_BRIDGE_CONTAINER="hermes-bridge"
readonly AGENT_DIAG_DEPLOYMENT="deployment/platform-agent-gateway"
# Every one-shot read gives up after this, so an unreachable cluster costs
# seconds per call on an exit that is often already an infrastructure failure.
readonly AGENT_DIAG_REQUEST_TIMEOUT="30s"
# A watch held if it lasted HEALTHY_SECONDS and exited 0: the request timeout
# below is sent to the apiserver, which ends the watch cleanly, as it does its
# own 30-60 minute close. One that held is reopened at once. Any other exit
# (fast, or a slow dial or hang that errors) is retried after this pause, at
# this pace while the cluster is unreachable.
readonly AGENT_DIAG_WATCH_RESTART_SECONDS=10
readonly AGENT_DIAG_WATCH_HEALTHY_SECONDS=30
# Each watch is also cut at this, so the loop re-checks that the eval is still
# alive every few minutes rather than once per apiserver-closed watch (up to
# an hour): a loop outliving a SIGKILLed eval is bounded by it.
readonly AGENT_DIAG_WATCH_REQUEST_TIMEOUT="300s"
# Absolute times only: a watch line is read hours after it was printed, so the
# relative ages `-o wide` prints would say nothing.
readonly AGENT_DIAG_WATCH_POD_COLUMNS="NAME:.metadata.name,PHASE:.status.phase,REASON:.status.reason,STARTED:.status.startTime,DELETING:.metadata.deletionTimestamp,CONTAINERS:.status.containerStatuses[*].name,RESTARTS:.status.containerStatuses[*].restartCount,LAST:.status.containerStatuses[*].lastState.terminated.reason,EXIT:.status.containerStatuses[*].lastState.terminated.exitCode,FINISHED:.status.containerStatuses[*].lastState.terminated.finishedAt"
readonly AGENT_DIAG_WATCH_EVENT_COLUMNS="FIRST:.firstTimestamp,LAST:.lastTimestamp,EVENT:.eventTime,COUNT:.count,TYPE:.type,REASON:.reason,OBJECT:.involvedObject.kind,NAME:.involvedObject.name,MESSAGE:.message"
# One line per pod, then one per container: restarts, the last termination
# (reason, exit code, when), and since when it has been running. Evicted pods
# carry their reason at pod level, so the pod line has status.reason.
readonly AGENT_DIAG_POD_STATUS_JSONPATH='{range .items[*]}{.metadata.name}{"\tphase="}{.status.phase}{"\treason="}{.status.reason}{"\tstarted="}{.status.startTime}{"\n"}{range .status.containerStatuses[*]}{"  "}{.name}{"\trestarts="}{.restartCount}{"\tlast="}{.lastState.terminated.reason}{"\texit="}{.lastState.terminated.exitCode}{"\tfinished="}{.lastState.terminated.finishedAt}{"\trunningSince="}{.state.running.startedAt}{"\n"}{end}{end}'

# ─── A2A component logs ──────────────────────────────────────────────────────
# Under spec.mode: next the operator renders the bus stack (NATS, the auth
# callout, the verifier, the gateway, the console, the provision Job) and the
# gateway spawns session (worker) pods. A crash-looping one of these fails the
# deploy, and `describe` says only "exit code 1": the reason is a line in the
# container's own log. collect_a2a_component_logs keeps, for every such pod,
# the current log and, when a container has restarted, the previous one, as
# a2a-<component>-<pod>.log and a2a-<component>-<pod>-previous.log.
# Operator-rendered pods carry this label, its value the component.
readonly A2A_DIAG_COMPONENT_LABEL="kubeagents.x-k8s.io/a2a-component"
# Session pods are the gateway's, not the operator's, so they carry the
# standard component key instead (sessionRole in a2a/gateway/spawn.go, which
# stamps them). They run the a2a-worker image, and their files are named for
# that.
readonly A2A_DIAG_SESSION_SELECTOR="app.kubernetes.io/component=a2a-session"
readonly A2A_DIAG_SESSION_COMPONENT="worker"
# One line per pod: name, component label (empty for a session pod), and the
# restart count of each container. The label key's dots are escaped for
# kubectl's JSONPath.
readonly A2A_DIAG_PODS_JSONPATH='{range .items[*]}{.metadata.name}{"\t"}{.metadata.labels.kubeagents\.x-k8s\.io/a2a-component}{"\t"}{.status.containerStatuses[*].restartCount}{"\n"}{end}'
# The agent's line tail, half its byte cap: there are up to A2A_DIAG_MAX_PODS
# of these, two files each. Most are quiet (a start, a bus connection, the
# failure), and a crash's previous log is a few lines. The A2A gateway is not:
# it logs every task's ingress, spawn and end, so on a long nightly its file
# keeps the most recent stretch, cut by the byte cap.
readonly A2A_DIAG_LOG_TAIL_LINES=20000
readonly A2A_DIAG_LOG_MAX_BYTES=$((4 * 1024 * 1024))
# A bound on the pods read, so a session leak cannot turn one run's artifacts
# into hundreds of files. The operator renders under a dozen pods and the
# gateway caps sessions at A2A_MAX_SESSIONS, so a healthy install is well under.
readonly A2A_DIAG_MAX_PODS=40
# AgentProfile workers run in their own namespace, the release namespace plus
# this suffix (charts/kube-agents/templates/profiles-namespace.yaml; named
# apart from hack/ci-deploy.sh's PROFILES_NAMESPACE_SUFFIX because ci-deploy.sh
# sources this file and both are readonly). Every worker pod there carries the
# profile's name under this label (lib.ProfileNameLabel), pool pod and Job pod
# alike. A Job's pod is gone as soon as its task settles: the dispatcher
# deletes the Job then (endJob, a2a/dispatch/job.go), and the Job's TTL
# (jobTTL, a2a/dispatch/kubejobs.go) is only the fallback. So the exit dump
# below finds the pool pods and little else, and the eval's lifetime watch
# streams each worker pod's log while it runs instead (A2A_DIAG_PROFILE_FOLLOW_
# below, _profile_log_follow_loop). The dump writes each pod's log to
# a2a-profile-<profile>-<pod>.log, under the component logs' line and byte
# caps, and the listing to a2a-profile-pods.txt. Neither is scrubbed, as no
# component log here is. The shipped worker logs its lifecycle, refusals and
# errors, not model turns or command output; a profile's own image logs what
# it logs.
readonly A2A_DIAG_PROFILES_NAMESPACE_SUFFIX="-profiles"
readonly A2A_DIAG_PROFILE_LABEL="kubeagents.x-k8s.io/agentprofile"
readonly A2A_DIAG_PROFILE_PODS_JSONPATH='{range .items[*]}{.metadata.name}{"\t"}{.metadata.labels.kubeagents\.x-k8s\.io/agentprofile}{"\t"}{.status.containerStatuses[*].restartCount}{"\n"}{end}'
# Its own bound, apart from A2A_DIAG_MAX_PODS: at exit the namespace holds a
# pool pod per profile and tier, and a Job pod only for a task still running.
readonly A2A_DIAG_MAX_PROFILE_PODS=20
# The stream: every POLL seconds the watch lists the profiles namespace and
# starts `kubectl logs -f` for each worker pod past Pending that it has not
# followed yet, so a Job's log is kept up to its container's exit though the
# pod is deleted right after. A pod that starts and is deleted inside one poll
# is missed. Bounds: at most MAX_LIVE streams at once (a new pod waits for the
# next poll), MAX_FOLLOWED pods over the eval, STREAM_BYTES read per
# container (kubectl's --limit-bytes applies to each container's request), and
# KEEP_BYTES of each pod's kept at the snapshot, as
# profile-watch-<profile>-<pod>.log, with the list of followed pods in
# profile-watch-pods.txt; a stream that reached its cap is marked there, since
# its end is missing. A stream that ended with under RETRY_BELOW_BYTES written
# (an error line) is started again on a later poll, up to TRIES starts; a
# retry appends to the log, after a marker line. No stream has a request
# timeout (it would cut a long task's log); each is a named pid of the loop,
# killed with it.
readonly A2A_DIAG_PROFILE_FOLLOW_POLL_SECONDS=5
readonly A2A_DIAG_PROFILE_FOLLOW_JSONPATH='{range .items[*]}{.metadata.name}{"\t"}{.metadata.labels.kubeagents\.x-k8s\.io/agentprofile}{"\t"}{.status.phase}{"\n"}{end}'
readonly A2A_DIAG_PROFILE_FOLLOW_MAX_LIVE=30
readonly A2A_DIAG_PROFILE_FOLLOW_MAX_FOLLOWED=100
readonly A2A_DIAG_PROFILE_FOLLOW_STREAM_BYTES=$((2 * 1024 * 1024))
readonly A2A_DIAG_PROFILE_FOLLOW_RETRY_BELOW_BYTES=1024
readonly A2A_DIAG_PROFILE_FOLLOW_TRIES=3
readonly A2A_DIAG_PROFILE_FOLLOW_KEEP_BYTES=$((1024 * 1024))
# Each bus server's own view, read from its monitoring port inside its pod:
# /jsz carries the JetStream meta cluster, and on its leader every peer with
# current and offline, the state a stream placement counts (a create refused
# "no suitable peers for placement" on three servers that all serve is
# otherwise undiagnosable from logs: #5644's smoke run); /routez the
# routes the server holds; /varz its version and build. The image each
# server's containers ran goes to a2a-nats-images.txt, so servers on
# different builds of a floating tag show. Each read is bounded by
# `timeout`, not by --request-timeout: that governs plain API calls and not an
# exec's stream, so a wedged node tunnel would otherwise hold the exit trap
# (the credential-proxy scrape above has the same bound for the same reason).
# 3 servers x 3 reads x the bound caps the whole at 90s.
readonly A2A_DIAG_NATS_COMPONENT="nats"
readonly A2A_DIAG_NATS_CONTAINER="nats"
readonly A2A_DIAG_NATS_MONITOR_URL="http://127.0.0.1:8222"
readonly A2A_DIAG_NATS_MONITOR_PATHS="jsz routez varz"
readonly A2A_DIAG_NATS_READ_MAX_BYTES=$((1024 * 1024))
readonly A2A_DIAG_NATS_EXEC_BOUND_SECONDS=10
# wget's own read timeout, inside the exec's bound, so a monitor that accepts
# and then stalls ends the read before the bound kills the exec.
readonly A2A_DIAG_NATS_WGET_TIMEOUT_SECONDS=5
# The first bytes of each bus server's current log file, beside the tail the
# component logs keep (A2A_DIAG_LOG_MAX_BYTES). The lane runs the bus at debug
# (#5708), and a server's bring-up, where its meta group forms, is at the start
# of a log a long run can push out of the tail. A log the kubelet rotated has
# lost it; the file then says so (collect_a2a_nats_monitor).
readonly A2A_DIAG_NATS_HEAD_MAX_BYTES=$((2 * 1024 * 1024))
readonly A2A_DIAG_NATS_IMAGES_JSONPATH='{range .items[*]}{.metadata.name}{"\t"}{range .status.containerStatuses[*]}{.name}={.imageID}{" "}{end}{"\n"}{end}'

# ─── Inference-replay shadow mode ────────────────────────────────────────────
# On by default (EVAL_REPLAY_SHADOW=false turns it off), this puts the shadow-mode replay proxy
# (hack/replay-proxy/README.md) in front of LiteLLM on the eval install and
# copies what it records to EVAL_REPLAY_SHADOW_BUCKET while the eval runs.
# hack/ci-deploy.sh builds the proxy image and turns on litellm.replayShadow;
# hack/ci-eval-pr.sh starts hack/replay-proxy/collect_shadow.py once it knows
# the host cluster and stops it from its EXIT trap. Both read the switch
# through resolve_replay_shadow below, so the two agree on whether it is on
# and on the job's tags. The proxy changes no verdict; the collector never
# fails the eval, and the EXIT trap waits a bounded time for its last pass.
#
# What the proxy records holds hashes of request text and the scrubbed text
# itself, so it goes to the private bucket only: the proxy's container is not
# the one collect_litellm_log reads, and the collector prints counts.
# The image hack/ci-deploy.sh builds, beside its other images in AR_REPO.
# shellcheck disable=SC2034 # read by hack/ci-deploy.sh, which sources this file
readonly REPLAY_SHADOW_IMAGE_NAME="replay-proxy-shadow"
# On by default, into the eval pool's private bucket (kube-agents-prow; the
# runners' grants: docs/ci-pool-projects.md). EVAL_REPLAY_SHADOW=false turns it
# off; EVAL_REPLAY_SHADOW_BUCKET points it elsewhere.
readonly REPLAY_SHADOW_DEFAULT="true"
readonly REPLAY_SHADOW_DEFAULT_BUCKET="kube-agents-replay-shadow"
# The proxy's pods and container (charts/kube-agents/templates/litellm.yaml).
readonly REPLAY_SHADOW_POD_SELECTOR="app=litellm,kubeagents.x-k8s.io/inference-role=replay-shadow"
readonly REPLAY_SHADOW_CONTAINER="replay-shadow-proxy"
# The job kinds, each its own folder in the bucket with its own IAM grants
# (docs/ci-pool-projects.md): a presubmit; a scheduled or post-merge run of
# main uploading as the nightly runner; and one uploading as any other account.
# Every presubmit runs pull-request code as prowjob-default-sa, so only
# REPLAY_SHADOW_NIGHTLY_RECORDER may write nightly/, and a scheduled run as
# prowjob-default-sa (the GitLab next lane) goes to nightly-untrusted/, which
# hack/replay-proxy/analyze_shadow.py never takes an answer from. Both runners
# may write nightly-untrusted/, so a nightly runner's night that fails the
# check below still records, as untrusted.
readonly REPLAY_SHADOW_KIND_PRESUBMIT="presubmit"
readonly REPLAY_SHADOW_KIND_NIGHTLY="nightly"
readonly REPLAY_SHADOW_KIND_NIGHTLY_UNTRUSTED="nightly-untrusted"
# The replay lane (EVAL_REPLAY_LANE=true) is a fourth, its own folder, which
# the analysis counts in no estimate.
readonly REPLAY_SHADOW_KIND_REPLAY_LANE="replay-lane"
# The account a run must upload as to be filed under nightly/: the collector's
# `gcloud storage cp` writes as gcloud's active account, so that is the one
# read (_replay_shadow_upload_identity).
readonly REPLAY_SHADOW_NIGHTLY_RECORDER="eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com"
# gcloud properties (or their CLOUDSDK_AUTH_* variables, which gcloud reads
# into them) under which its calls run as someone other than the account
# `gcloud auth list` shows. Any of them set, the run is not filed as nightly.
readonly REPLAY_SHADOW_GCLOUD_IDENTITY_OVERRIDES=(auth/impersonate_service_account auth/access_token_file auth/credential_file_override)
# The proxy Deployment and the variable the chart stamps the kind into
# (charts/kube-agents/templates/litellm.yaml). The eval reads the kind back
# from it, so the collector's folder is the kind on the deploy's lines.
readonly REPLAY_SHADOW_DEPLOYMENT="inference-replay-shadow"
readonly REPLAY_SHADOW_PROXY_KIND_VAR="REPLAY_JOB_KIND"
readonly REPLAY_SHADOW_KUBECTL_TIMEOUT="30s"
# ─── Inference replay: record and replay modes ───────────────────────────────
# The proxy's three modes (hack/replay-proxy/README.md, "Modes"). A trusted
# nightly records: it saves answers, and the collector uploads those graded
# runs gave, passing or failing, to the shared cache bucket (EVAL_REPLAY_RECORD=false keeps it in
# shadow mode); only a trusted nightly, filed nightly, records, never a
# nightly-untrusted one. Only REPLAY_SHADOW_NIGHTLY_RECORDER may create objects
# in the cache bucket (docs/ci-pool-projects.md). The replay lane (EVAL_REPLAY_LANE=true, a periodic on main)
# replays them and gates nothing. A presubmit never records: the cache must
# never take an answer from pull-request code
# (examples/inference-replay/eval-design.md, "Who can write to the cache").
# It stays in shadow mode unless EVAL_REPLAY_PRESUBMIT replays the base's
# listed cases (REPLAY_PRESUBMIT_* below).
readonly REPLAY_MODE_SHADOW="shadow"
readonly REPLAY_MODE_RECORD="record"
readonly REPLAY_MODE_REPLAY="replay"
readonly REPLAY_RECORD_DEFAULT="true"
readonly REPLAY_CACHE_DEFAULT_BUCKET="kube-agents-replay-cache"
# The cache directory in the proxy's data volume (litellm.replayShadow.cacheDir),
# by its name there and its path in the pod.
readonly REPLAY_CACHE_SUBDIR="replay-cache"
readonly REPLAY_CACHE_POD_DIR="/data/${REPLAY_CACHE_SUBDIR}"
# Record mode publishes every five minutes, so a night the deadline cuts keeps
# what its graded cases recorded. Record and replay give the collector's last
# pass longer than shadow does (the last publish, or the lane's report), and
# the EXIT trap waits that long plus room to exit.
readonly REPLAY_RECORD_PUBLISH_INTERVAL_SECONDS=300
readonly REPLAY_MODE_FINAL_DEADLINE_SECONDS=240
readonly REPLAY_MODE_STOP_WAIT_SECONDS=255
# The lane replays what nightlies selected in the last 30 hours (the night's
# three jobs), under two disk budgets (fetch_cache.py, #7036). What replay
# serves (answers, alternates, weights, slots, variants) gets 1 GiB, sized to
# hold a day that pools two recording nights with room to spare. The stored
# messages a miss is diagnosed from are never served and get their own
# 512 MiB, so neither can take the other's room. The proxy's data volume holds
# both beside its logs and store, and the chart's replay-mode budget for those
# leaves room for this (charts/kube-agents/templates/litellm.yaml;
# tests/test_chart_replay_shadow.py).
readonly REPLAY_LANE_CACHE_MAX_AGE_HOURS=30
readonly REPLAY_LANE_CACHE_MAX_BYTES=$((1024 * 1024 * 1024))
readonly REPLAY_LANE_MESSAGE_MAX_BYTES=$((512 * 1024 * 1024))
# A recording names the commit its checkout was at, and the lane's report the
# commit it replayed: a full SHA-1, publish_cache.COMMIT_PATTERN. Anything else
# goes to the collector as empty, which it takes, rather than as a value it
# would refuse and so collect nothing.
readonly REPLAY_COMMIT_RE='^[0-9a-f]{40}$'
# What the lane's Prow job exports as REPLAY_LANE_COMMIT_SOURCE: it checked out
# the commit the newest recording night ran (fetch_cache.py --print-commit), or
# stayed on main because no record named one or the fetch failed.
readonly REPLAY_LANE_COMMIT_SOURCE_RECORDING="recording"
readonly REPLAY_LANE_COMMIT_SOURCE_MAIN="main"
# Where prepare_replay_lane_cache has fetch_cache.py write the newest night's
# builds by commit (--night-out), so the lane's report grades each case against
# the night that ran the commit it replays (--newest-night).
readonly REPLAY_LANE_NEWEST_NIGHT_FILE="newest-night.json"
# The commit the lane's report-only anchor check (_replay_lane_check_ancestor_anchor)
# passes to fetch_cache.py --ancestor-of: the checkout.
readonly REPLAY_LANE_ANCESTOR_REF="HEAD"
# The variable the chart stamps the mode into, read back the same way: the
# deploy decides the mode once, and the eval's collector runs in that mode.
readonly REPLAY_SHADOW_PROXY_MODE_VAR="REPLAY_MODE"
# The one Prow JOB_TYPE that records: the nightly periodics, which check out
# main by their extra_refs. A postsubmit is filed nightly but never records:
# no recorder postsubmit exists, and one on a release branch must not write.
readonly REPLAY_RECORD_JOB_TYPE="periodic"
# What prepare_replay_lane_cache reports for a Deployment it could not read.
readonly REPLAY_SHADOW_MODE_UNREADABLE="(unreadable)"
readonly REPLAY_SHADOW_PULL_REFS=(PULL_NUMBER PULL_BASE_REF PULL_BASE_SHA PULL_PULL_SHA PULL_REFS)
# EVAL_REPLAY_PROXY_FROM_BASE=true (default false) builds the proxy image from
# PULL_BASE_SHA's tree instead of the checkout's, so a pull request cannot
# change the code that decides key equality and what to serve
# (examples/inference-replay/eval-design.md, "The proxy can't come from the
# pull request"). Off, the build is what it was. It changes no mode by itself
# (stage_replay_proxy_base); EVAL_REPLAY_PRESUBMIT, which needs it, does.
readonly REPLAY_PROXY_FROM_BASE_DEFAULT="false"
# Where the base's files are extracted, under the repository root so the
# Cloud Build upload carries them (cloudbuild-ci.yaml's replay-shadow-proxy
# step builds from it), and every path hack/replay-proxy/Dockerfile copies.
readonly REPLAY_PROXY_BASE_CONTEXT_DIR=".replay-proxy-base"
# What the deploy log names when the base normalizer's version cannot be read.
readonly REPLAY_PROXY_BASE_VERSION_UNREADABLE="unreadable"
readonly REPLAY_PROXY_DOCKERFILE="hack/replay-proxy/Dockerfile"
readonly REPLAY_PROXY_BASE_PATHS=(hack/replay-proxy agents/chat/defaults/plugins/common/redactor.py agents/platform/scripts/worker_transcript.py bench/kube_agents_bench/shell_words.py)
# The clonerefs remote, fetched from when the base is not in the checkout.
readonly REPLAY_PROXY_BASE_REMOTE="origin"
# EVAL_REPLAY_PRESUBMIT=true (default false) replays a trusted nightly's answers
# on a pull request's run, for the cases REPLAY_PRESUBMIT_CASES_FILE lists at
# PULL_BASE_SHA, never the pull request's own copy, so a pull request cannot
# add itself (hack/replay-proxy/README.md, "Replay in presubmits"). It needs
# EVAL_REPLAY_PROXY_FROM_BASE=true, so the proxy, its normalizer and the fetch
# and seed scripts are the base's too. An empty list keeps the proxy in shadow
# mode. Unlike the replay lane, a cache it cannot fetch or seed never fails the
# run: every request then goes live (prepare_replay_presubmit_cache).
readonly REPLAY_PRESUBMIT_DEFAULT="false"
# A Tide batch belongs to no one pull request: the switch changes nothing on it.
readonly REPLAY_PRESUBMIT_BATCH_JOB_TYPE="batch"
readonly REPLAY_PRESUBMIT_CASES_FILE="hack/eval/replay-presubmit-cases.txt"
# Every listed case must be one the presubmit runs, in the base's roster.
readonly REPLAY_PRESUBMIT_ROSTER_FILE="hack/eval/presubmit-cases.txt"
readonly REPLAY_PRESUBMIT_ROSTER_ENTRY_PREFIX="./tasks/"
readonly REPLAY_PRESUBMIT_ROSTER_ENTRY_SUFFIX="/task.yaml"
# A case id as the proxy takes one in REPLAY_SERVE_CASES (replay_proxy.CASE_ID_RE,
# the chart schema's serveCases pattern, fetch_cache.CASE_ID_RE;
# tests/test_ci_replay_shadow.py holds them equal).
readonly REPLAY_PRESUBMIT_CASE_RE='^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$'
# The base's scripts the eval runs: fetch_cache.py and collect_shadow.py, with
# the modules they import, all in this one directory.
readonly REPLAY_PRESUBMIT_BASE_SCRIPTS_DIR="hack/replay-proxy"
# What the presubmit's fetch asks of the base's fetch_cache.py beyond the lane's
# window and budgets: no stored messages, which only a miss's snippets read (a
# pull request serves only the listed cases, and the copy's time grows with the
# object count). A base whose fetch_cache.py predates a flag is asked without
# it (_replay_presubmit_fetch_flags), never refused.
readonly REPLAY_PRESUBMIT_FETCH_FLAGS=(--no-messages)
# How many more times the lane seeds a proxy pod whose seed failed, each once
# the pod reads Ready (collect_shadow.py --seed-retries). A lane can't start its
# replay arm with a pod that lacks the cache, so it retries; a presubmit passes
# none and keeps its own fallback (it warns, runs, and the collector seeds the
# pod at its next pass).
readonly REPLAY_LANE_SEED_RETRIES=2
# The deploy starts that fetch in the background (start_replay_presubmit_fetch),
# so its 20-40 minutes overlap the image build and the install, and the eval
# waits for it before its first case (prepare_replay_presubmit_cache). The two
# are separate processes of one Prow job. The deploy makes the fetch's
# directory with mktemp under TMPDIR (never ARTIFACTS, which is uploaded), mode
# 700, with a random nonce in it, and leaves its path and the nonce in a
# handoff file named for BUILD_ID beside it, mode 600. The eval takes the
# directory only when both are ours, private, and agree on the nonce, and only
# as data: it runs the seed and the collector from its own extract of the base.
readonly REPLAY_PRESUBMIT_FETCH_DIR_PREFIX="kube-agents-replay-presubmit-fetch-"
readonly REPLAY_PRESUBMIT_FETCH_DIR_TEMPLATE_SUFFIX="XXXXXXXX"
readonly REPLAY_PRESUBMIT_FETCH_DIR_SUFFIX_RE='^[A-Za-z0-9]+$'
readonly REPLAY_PRESUBMIT_FETCH_HANDOFF_SUFFIX=".handoff"
readonly REPLAY_PRESUBMIT_FETCH_NONCE_FILE="nonce"
readonly REPLAY_PRESUBMIT_FETCH_NONCE_BYTES=16
readonly REPLAY_PRESUBMIT_FETCH_NONCE_RE='^[0-9a-f]{32}$'
readonly REPLAY_PRESUBMIT_FETCH_DIR_MODE="700"
# The same with the setgid bit, which a directory made under a setgid TMPDIR (an
# fsGroup volume) inherits on Linux; it grants no access, so it is accepted too.
# The leading zeros make GNU chmod clear it rather than keep it.
readonly REPLAY_PRESUBMIT_FETCH_DIR_SETGID_MODE="2700"
readonly REPLAY_PRESUBMIT_FETCH_DIR_CHMOD="00700"
readonly REPLAY_PRESUBMIT_FETCH_HANDOFF_MODE="600"
readonly REPLAY_PRESUBMIT_FETCH_UMASK="077"
# Where a process's state is read (its zombie state included), when the host has it.
readonly REPLAY_PRESUBMIT_PROC_DIR="/proc"
# What the directory holds beside base/, cache/ and keep/: the fetch's stdout
# and stderr, the background worker's pid and the fetch's (its process group),
# the worker's verdict (the fetch's exit status, or one of the three words
# below), and the base and case list it was started for.
readonly REPLAY_PRESUBMIT_FETCH_LOG="fetch.log"
readonly REPLAY_PRESUBMIT_FETCH_PID_FILE="worker.pid"
readonly REPLAY_PRESUBMIT_FETCH_CHILD_FILE="fetch.pid"
readonly REPLAY_PRESUBMIT_FETCH_STATUS_FILE="status"
readonly REPLAY_PRESUBMIT_FETCH_BASE_FILE="base-sha"
readonly REPLAY_PRESUBMIT_FETCH_CASES_FILE="cases"
readonly REPLAY_PRESUBMIT_FETCH_TIMED_OUT="timed_out"
readonly REPLAY_PRESUBMIT_FETCH_ORPHANED="orphaned"
readonly REPLAY_PRESUBMIT_FETCH_STOPPED="stopped"
# How long the eval waits, at its first case, for a fetch still running. The
# deploy took 23-40 minutes on 2026-12-16 and the fetch without stored messages
# would have taken 18-27 at that morning's peak (about 43k objects at 1.6-2.2k
# a minute), so most runs wait for nothing; past this the run goes live rather
# than holding every case for a copy that saves less than the wait.
readonly REPLAY_PRESUBMIT_FETCH_WAIT_SECONDS=900
# The fetch's own bound, so a run that never reaches the wait (a failed deploy
# whose trap did not run) cannot leave it copying: past it the worker stops the
# fetch. Above the longest deploy plus the wait.
readonly REPLAY_PRESUBMIT_FETCH_MAX_SECONDS=3600
# The worker's and the waiter's pace, and how long a stop waits for the worker
# to stop the fetch before it kills both.
readonly REPLAY_PRESUBMIT_FETCH_POLL_SECONDS=5
readonly REPLAY_PRESUBMIT_FETCH_STOP_WAIT_SECONDS=10
readonly REPLAY_PRESUBMIT_FETCH_STOP_POLL_SECONDS=1
# The fetch's log is its summary line and a few notes; the tail bounds a noisy one.
readonly REPLAY_PRESUBMIT_FETCH_LOG_TAIL_LINES=20
readonly REPLAY_PRESUBMIT_PID_RE='^[1-9][0-9]*$'
# _replay_presubmit_await_fetch's answers beyond 0: go live, or fetch here instead.
readonly REPLAY_PRESUBMIT_AWAIT_LIVE=1
readonly REPLAY_PRESUBMIT_AWAIT_REFETCH=2
# The chart value the proxy's REPLAY_SERVE_CASES comes from, a list: replay
# serves only requests whose eval run tag names one of these cases, and every
# other request goes live (miss role case_not_served).
readonly REPLAY_PRESUBMIT_SERVE_CASES_VALUE="litellm.replayShadow.serveCases"
# EVAL_REPLAY_RERECORD=true (default false) is the re-record job's run
# (hack/replay-proxy/README.md, "Re-recording after main's prompts move"): the
# nightly's record path, for only the cases REPLAY_PRESUBMIT_CASES_FILE lists,
# so a prompt change merged during the day reaches the cache before the next
# night. Every refusal is an error, since a job that sets it asked to spend a
# lease and model calls on a recording: a periodic only, with no pull-request
# ref, never beside the lane or presubmit replay, and it must resolve to record
# mode (_resolve_replay_rerecord). check_replay_rerecord_checkout holds the
# checkout to main's history, fetched from REPLAY_RERECORD_MAIN_URL.
readonly REPLAY_RERECORD_DEFAULT="false"
readonly REPLAY_RERECORD_MAIN_URL="https://github.com/gke-labs/kube-agents.git"
readonly REPLAY_RERECORD_MAIN_REF="refs/heads/main"
# The re-record job's Prow name. fetch_cache.py keeps that job's builds out of
# every night by it (RERECORD_JOB_NAME there, which a test holds equal), so a
# re-record under any other name could join the nightly's night and anchor the
# lane: the switch is refused on any other job.
readonly REPLAY_RERECORD_JOB_NAME="ci-kube-agents-replay-rerecord"
# A bucket name of 3-63 characters (dotted names past 63 are not accepted),
# and the shapes of the tags that become object paths.
readonly REPLAY_SHADOW_BUCKET_RE='^[a-z0-9][a-z0-9_.-]{1,61}[a-z0-9]$'
readonly REPLAY_SHADOW_BUILD_RE='^[A-Za-z0-9][A-Za-z0-9._-]*$'
readonly REPLAY_SHADOW_PR_RE='^[1-9][0-9]*$'
# The collector's pace (the chart closes a segment 30 s after its first line),
# the bound on its last pass, and how long the EXIT trap waits for it after
# TERM: the last pass's deadline plus room to exit.
readonly REPLAY_SHADOW_COLLECTOR_INTERVAL_SECONDS=30
readonly REPLAY_SHADOW_COLLECTOR_FINAL_DEADLINE_SECONDS=60
readonly REPLAY_SHADOW_COLLECTOR_STOP_WAIT_SECONDS=75
readonly REPLAY_SHADOW_COLLECTOR_POLL_SECONDS=1
# Counts and error classes only, so an artifact like the others.
readonly REPLAY_SHADOW_COLLECTOR_LOG="replay-shadow-collector.log"
REPLAY_SHADOW_COLLECTOR_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/replay-proxy/collect_shadow.py"
# The answer-path check a recording nightly runs before it records (#9151), and
# the verifier whose IAM check it reuses; its findings go to this artifact.
REPLAY_PRERECORD_CHECK_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/replay-proxy/prerecord_check.py"
REPLAY_PRERECORD_VERIFIER="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/scripts/verify_ci_pool_project.py"
readonly REPLAY_PRERECORD_REPORT="replay-prerecord-check.json"
# The re-record splits the check (I-871). After its deploy it enforces every
# check whose leftover can change an answer the proxy records as a 200: a
# mutating webhook (rewrites LiteLLM's or the proxy's pods in fields the
# answer-path check doesn't compare), kube-dns and the Cloud DNS zones (can
# redirect the in-cluster name the proxy reaches LiteLLM by, over plain HTTP),
# the agent namespace, host-reaching pods and DaemonSets (sit beside or under
# the proxy's traffic and process; a DaemonSet that matches no node yet has no
# pod for check_host_pods to read, but gets one on the next node), controllers
# whose pod template reaches the host (a Deployment at zero replicas or a
# CronJob that hasn't fired starts such a pod during the run), and the answer
# path itself. Before it claims it runs the one that can't, report-only
# (replay_preclaim_check, hack/ci-replay-preclaim-check.sh): an IAM grant is
# reach during the run, the live tampering the check never defended against,
# not state on the answer path.
readonly REPLAY_PRECLAIM_CHECKS="check_iam"
readonly REPLAY_RERECORD_POSTDEPLOY_CHECKS="check_webhooks,check_kube_dns,check_namespace,check_daemonsets,check_host_pods,check_controller_templates,check_dns_zones,check_answer_path"
readonly REPLAY_PRECLAIM_REPORT="replay-preclaim-check.json"
# A pool project's check takes about half a minute; the cap keeps a hung read
# off the shard's critical path.
readonly REPLAY_PRERECORD_TIMEOUT_SECONDS=180
# The check's own budget stops this much sooner, so it writes its report before
# `timeout` (when the host has one) would kill it, and bounds itself when it hasn't.
readonly REPLAY_PRERECORD_REPORT_MARGIN_SECONDS=15
REPLAY_CACHE_FETCH_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/replay-proxy/fetch_cache.py"
# A directory in this checkout, for the commit it is at (_replay_checkout_commit).
REPLAY_CHECKOUT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# get_cluster_credentials <cluster> <region> <project>
#
# Runs `gcloud container clusters get-credentials` for the cluster, up to
# GKE_GET_CREDENTIALS_ATTEMPTS times while the failure is a 503
# (GKE_GET_CREDENTIALS_UNAVAILABLE_RE). Prints gcloud's stderr after every
# attempt, and returns gcloud's own exit status for the last one. The `||`
# keeps a failed attempt from ending a `set -e` caller before the retry.
#
# Every attempt chooses the endpoint again. gke_dns_endpoint_flag reads the
# cluster from the same API and gives an empty flag when that read fails, so
# a retry does not reuse a flag chosen during the outage. A read that fails
# on an attempt whose get-credentials call passes still gives the IP
# endpoint, as it did before the retry.
get_cluster_credentials() {
  local cluster=$1 region=$2 project=$3
  local attempt rc delay stderr_file
  stderr_file="$(mktemp)"
  for ((attempt = 1; attempt <= GKE_GET_CREDENTIALS_ATTEMPTS; attempt++)); do
    rc=0
    gke_dns_endpoint_flag "${cluster}" "${region}" "${project}"
    # Unquoted on purpose: empty must contribute no argument. See gke_dns_endpoint.sh.
    # shellcheck disable=SC2086
    gcloud container clusters get-credentials "${cluster}" --region "${region}" --project "${project}" --quiet \
      $GKE_DNS_ENDPOINT_FLAG 2>"${stderr_file}" || rc=$?
    cat "${stderr_file}" >&2
    if [ "${rc}" -eq 0 ]; then
      break
    fi
    if ! grep -Eq "${GKE_GET_CREDENTIALS_UNAVAILABLE_RE}" "${stderr_file}"; then
      break
    fi
    if [ "${attempt}" -ge "${GKE_GET_CREDENTIALS_ATTEMPTS}" ]; then
      echo "ERROR: get-credentials got a 503 from the GKE API on all ${GKE_GET_CREDENTIALS_ATTEMPTS} attempts; giving up (exit ${rc})." >&2
      break
    fi
    delay=$((GKE_GET_CREDENTIALS_RETRY_DELAY_SECONDS * attempt))
    echo "WARNING: get-credentials attempt ${attempt} of ${GKE_GET_CREDENTIALS_ATTEMPTS} got a 503 from the GKE API, retrying in ${delay}s..." >&2
    sleep "${delay}"
  done
  rm -f "${stderr_file}"
  return "${rc}"
}

# The release description ci-deploy.sh's helm install stamps, and
# kube_agents_bench.watcher_submit's toggle compares (its DESCRIPTION_PREFIX,
# kept in step by scripts/test_ci_eval_watcher_submit.py): the digest of the
# chart tree the release was installed from. The chart's version does not
# change from commit to commit, so it cannot say whether a release came from
# this checkout's chart; the toggle upgrades it with --reuse-values and must
# not do so over a release some other chart made.
# shellcheck disable=SC2034 # read by hack/ci-deploy.sh, which sources this file
readonly CHART_DIGEST_DESCRIPTION_PREFIX="chart-digest="

# chart_digest <chart dir>: one sha256 over the chart's git-tracked files, each
# by its content and its path relative to the chart, in byte order. Only
# tracked files: never a values or override file dropped beside the chart, and
# never anything the deploy passes with --set or --set-file, which hold
# credentials (a hash of a low-entropy secret leaks it). Prints the hex digest,
# or nothing and non-zero outside a git checkout or for a chart with no tracked
# file or a tracked file missing from the tree.
chart_digest() {
  local digest
  digest="$(
    set -o pipefail
    cd "$1" || exit 1
    git ls-files --error-unmatch -- . >/dev/null 2>&1 || exit 1
    git ls-files -z -- . | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1
  )" || return 1
  printf '%s\n' "${digest}"
}

ensure_helm() {
  if command -v helm >/dev/null 2>&1; then
    return 0
  fi
  local arch sha dir
  if [ "$(uname -s)" != "Linux" ]; then
    echo "ERROR: no helm on PATH and the pinned download covers Linux only. Install helm and re-run." >&2
    return 1
  fi
  case "$(uname -m)" in
    x86_64) arch="amd64"; sha="$HELM_SHA256_LINUX_AMD64" ;;
    aarch64 | arm64) arch="arm64"; sha="$HELM_SHA256_LINUX_ARM64" ;;
    *)
      echo "ERROR: no helm on PATH and no pinned download for architecture '$(uname -m)'. Install helm and re-run." >&2
      return 1
      ;;
  esac
  dir="/tmp/kube-agents-helm-${HELM_VERSION}-${arch}"
  if [ ! -x "${dir}/helm" ]; then
    # Each step is checked here rather than left to the caller's set -e: a
    # caller that runs this as `ensure_helm || true` (the pre-record check)
    # turns errexit off inside it, and an unverified binary must never reach
    # PATH or the cache. The download, checksum and unpack happen in a private
    # staging directory beside the cache, and the verified binary is renamed
    # into place only at the end, so a call killed mid-unpack leaves no
    # executable helm there, and a failing call removes only its own staging,
    # never another job's verified helm.
    local stage
    mkdir -p "$dir" || return 1
    if ! stage="$(mktemp -d "${dir}.stage.XXXXXX")"; then
      echo "ERROR: could not make a staging directory for helm ${HELM_VERSION}." >&2
      return 1
    fi
    if ! curl -fsSL --connect-timeout "$HELM_DOWNLOAD_CONNECT_TIMEOUT" --max-time "$HELM_DOWNLOAD_MAX_SECONDS" \
      --retry "$HELM_DOWNLOAD_RETRIES" --retry-all-errors \
      "https://get.helm.sh/helm-${HELM_VERSION}-linux-${arch}.tar.gz" -o "${stage}/helm.tar.gz"; then
      echo "ERROR: could not download helm ${HELM_VERSION}." >&2
      rm -rf "$stage"
      return 1
    fi
    if ! echo "${sha}  ${stage}/helm.tar.gz" | sha256sum -c - >/dev/null; then
      echo "ERROR: helm ${HELM_VERSION} (${arch}) failed its checksum; not using it." >&2
      rm -rf "$stage"
      return 1
    fi
    if ! tar -xzf "${stage}/helm.tar.gz" -C "$stage" --strip-components=1 "linux-${arch}/helm" ||
      ! mv -f "${stage}/helm" "${dir}/helm"; then
      echo "ERROR: could not unpack helm ${HELM_VERSION}." >&2
      rm -rf "$stage"
      return 1
    fi
    rm -rf "$stage"
  fi
  export PATH="${dir}:${PATH}"
  echo "Installed helm ${HELM_VERSION} (${arch}) to ${dir}"
}

# ─── Bench Result Collection (runs on PASS as well as on failure) ──────────────
# Split out of dump_prow_artifacts_on_failure, which wraps its whole body in
# `if [ "$exit_code" -ne 0 ]`. That meant the eval job had NEVER kept a record
# from a passing run -- exactly backwards for a rate-based gate, whose baseline
# store is built from green runs on main. The copy is one `cp`, so there is no
# reason to condition it; the expensive diagnostics (describe pods, gcloud
# builds list, the controller and auth-sidecar tails) stay failure-only below.
#
# Callers must invoke this BEFORE dump_prow_artifacts_on_failure: that function
# reads `$?` on its first line, so anything running ahead of it must leave the
# status alone. Every command here ends in `|| true` for that reason.
collect_bench_results() {
  local artifact_dir="${ARTIFACTS:-/tmp/artifacts}"
  mkdir -p "${artifact_dir}" || true

  # Devops-bench Evaluation Results (if run in eval script)
  # BENCH_DIR, when the caller set one: on a pull request hack/ci-eval-pr.sh
  # runs devops-bench from a copy of main's bench/, which is where its
  # relative results/ lands.
  local results_dir="${BENCH_DIR:-${SCRIPT_DIR}/../bench}/results"
  if [ -d "${results_dir}" ]; then
    cp -r "${results_dir}/"* "${artifact_dir}/" 2>/dev/null || true
  elif [ -d "/app/results" ]; then
    cp -r /app/results/* "${artifact_dir}/" 2>/dev/null || true
  fi
  cp results_*.json "${artifact_dir}/" 2>/dev/null || true
}

# ─── Byte caps ───────────────────────────────────────────────────────────────
# Every container log the `collect_*` functions below keep is bounded twice:
# kubectl's line tail, then a byte cap, the last N bytes of what kubectl
# printed. The cap used to be `| tail -c N` on the pipe. GNU tail takes
# exactly N there; uutils tail, the coreutils of Ubuntu 26.04 (rust-coreutils
# 0.8.0 and 0.10.0, and upstream 0.12.0), keeps whole read chunks after a
# short read and prints more than N (uutils/coreutils#15804), so a capture on
# such a runner ran past its cap and the tests that pin the cap read
# 8851062 != 8388608. On a regular file both implementations seek and take
# exactly N, so the stream is spooled to a file first and the cap is taken
# from that; the watch tails in _stop_agent_pod_watch already read files and
# are unchanged. Same contract as the collectors: every command ends in
# `|| true`, a read that fails leaves what it printed (or the last N bytes of
# what reached the spool if the disk fills mid-stream), and the spool is
# removed either way.
last_bytes() {
  local max="$1" out="$2" spool
  spool="$(mktemp "${TMPDIR:-/tmp}/last-bytes.XXXXXX" 2>/dev/null)" || spool="${out}.spool"
  cat > "${spool}" || true
  tail -c "${max}" "${spool}" > "${out}" || true
  rm -f -- "${spool}" || true
}

# ─── Gateway Log Collection (runs on PASS as well as on failure) ──────────────
# The bounded tail of the platform-agent-gateway log, written on every exit
# (GATEWAY_LOG_TAIL_LINES / GATEWAY_LOG_MAX_BYTES above say why and how much).
# Same contract as collect_bench_results: every command ends in `|| true`, so
# it leaves `$?` alone for a dumper that runs after it, and a cluster that
# cannot be reached costs the run its gateway log and nothing else. The
# failure dumper below calls this rather than taking its own, shorter tail, so
# the failure path never overwrites the every-run capture with less.
# Once per process, like collect_agent_pod_diagnostics: a later call in the
# same process (the failure dumper's through the EXIT trap) must not
# overwrite the eval's log with a replacement pod's.
# Read with a default, so the function alone, without this assignment, still
# runs under `set -u` (the test suites lift it that way).
GATEWAY_LOG_COLLECTED=""
collect_gateway_log() {
  [ -z "${GATEWAY_LOG_COLLECTED:-}" ] || return 0
  GATEWAY_LOG_COLLECTED=1
  local artifact_dir="${ARTIFACTS:-/tmp/artifacts}"
  local ns="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}"
  mkdir -p "${artifact_dir}" || true
  # Pinned to the agent cluster when the pin is known: the task loop's tofu
  # stacks repoint kubectl's current context at their own clusters
  # (bench/README.md) and the EXIT trap runs after the last of them, so the
  # ambient context is not reliably the host by then. AGENT_CLUSTER_CONTEXT
  # is the pin ci-eval-pr.sh exports for the bench's own kubectl; unset (the
  # deploy script's failure path) the ambient context is the host cluster.
  # shellcheck disable=SC2086
  kubectl ${AGENT_CLUSTER_CONTEXT:+--context "${AGENT_CLUSTER_CONTEXT}"} logs deployment/platform-agent-gateway \
    -n "${ns}" --tail="${GATEWAY_LOG_TAIL_LINES}" 2>&1 \
    | last_bytes "${GATEWAY_LOG_MAX_BYTES}" "${artifact_dir}/platform-agent-gateway.log" || true
}

# ─── LiteLLM Log Collection (runs on PASS as well as on failure) ──────────────
# The LITELLM_LOG_ constants above say what and why. Same contract as
# collect_gateway_log: every command ends in `|| true`, so `$?` is left for
# the dumper; pinned to AGENT_CLUSTER_CONTEXT for the same reason; once per
# process, so the failure dumper's call after the trap's keeps the first
# capture rather than writing the file again with different contents.
# An install without the Deployment (litellm.enabled=false, or one that names
# it otherwise) is a note, not a failure: the note goes to the job log and is
# the file's content, so the artifact says why it holds no log. A `get` that
# fails for any other reason (an unreachable cluster) is written the same way.
# `--ignore-errors` so one replica's failed read does not stop the other's.
LITELLM_LOG_COLLECTED=""
collect_litellm_log() {
  [ -z "${LITELLM_LOG_COLLECTED:-}" ] || return 0
  LITELLM_LOG_COLLECTED=1
  local artifact_dir="${ARTIFACTS:-/tmp/artifacts}"
  local ns="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}"
  local log="${artifact_dir}/${LITELLM_LOG_ARTIFACT}"
  local kctl=(kubectl)
  if [ -n "${AGENT_CLUSTER_CONTEXT:-}" ]; then
    kctl+=(--context "${AGENT_CLUSTER_CONTEXT}")
  fi
  mkdir -p "${artifact_dir}" || true
  local found=""
  if ! found=$("${kctl[@]}" get "${LITELLM_LOG_DEPLOYMENT}" -n "${ns}" -o name \
    --request-timeout="${LITELLM_LOG_REQUEST_TIMEOUT}" 2>&1); then
    echo "note: no LiteLLM log for this run: ${LITELLM_LOG_DEPLOYMENT} in ${ns} could not be read: ${found//$'\n'/ }" \
      | tee "${log}" || true
    return 0
  fi
  "${kctl[@]}" logs -l "${LITELLM_LOG_POD_SELECTOR}" -c "${LITELLM_LOG_CONTAINER}" -n "${ns}" \
    --prefix --ignore-errors --tail="${LITELLM_LOG_TAIL_LINES}" 2>&1 \
    | last_bytes "${LITELLM_LOG_MAX_BYTES}" "${log}" || true
}

# ─── Credential-proxy event lines (kept whole, from every read of the log) ───
# keep_credential_proxy_event_lines <broker log file> adds, to the job's
# CREDENTIAL_PROXY_EVENT_LINES_ARTIFACT, each line of that file whose
# CREDENTIAL_PROXY_EVENT_FIELD is CREDENTIAL_PROXY_KEPT_EVENT and that the
# artifact does not hold yet, as the broker wrote it. The log artifact is the
# end of the log, cut twice, and kubectl serves the container's current log
# file only, so the lines of a case that ran early are in neither by the time
# the trap reads. The read each repetition makes as it finishes
# (extract_rep_forge_rate_limits) is earlier, and that read and the trap's
# both feed this. The artifact holds what a read still held, so no artifact,
# or no line for a write, does not show that no write occurred: a repetition
# with no run directory makes no read, a read that timed out stops the job's
# later ones, and a line the log rotated away before any read reached it is
# in none (a repetition's `covered`, in its rate-limit file, says whether its
# own read reached back past its start). A line more than one read saw is
# kept once: units run in parallel against one broker, so the artifact is
# read and appended under a lock on it. It is only ever appended to, so a
# caller that reuses an artifact directory keeps the earlier run's lines. The
# broker sanitises and caps every field of the kept event
# (profile_write_record), and these are lines the log artifact already keeps
# when they fall in its tail, in the same directory. A line the caller's read
# cut in two is not JSON and is left out, and a last line of the artifact that
# a stopped writer left cut is closed before the next one. Says how many
# lines it added, when it found any new; at CREDENTIAL_PROXY_EVENT_LINES_MAX
# lines it adds none and says how many of this read's it left out. Never
# fails the caller.
keep_credential_proxy_event_lines() {
  local source="$1"
  [ -n "${source}" ] && [ -f "${source}" ] || return 0
  local artifact_dir="${ARTIFACTS:-/tmp/artifacts}"
  python3 -c '
import fcntl, json, os, sys
source, out, field, event, cap = sys.argv[1:6]
found = []
with open(source, encoding="utf-8", errors="replace") as handle:
    for line in handle:
        if event not in line:
            continue
        line = line.rstrip("\n")
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get(field) == event:
            found.append(line)
if not found:
    sys.exit(0)
os.makedirs(os.path.dirname(out), exist_ok=True)
with open(out, "a+", encoding="utf-8", errors="replace") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    handle.seek(0)
    text = handle.read()
    kept = set(text.split("\n"))
    new = [line for line in dict.fromkeys(found) if line not in kept]
    added = new[:max(int(cap) - text.count("\n"), 0)]
    if added:
        handle.write(("\n" if text and not text.endswith("\n") else "") + "".join(line + "\n" for line in added))
if new:
    print("credential-proxy event lines: added=%d left_out_of_this_read=%d" % (len(added), len(new) - len(added)))
' "${source}" "${artifact_dir}/${CREDENTIAL_PROXY_EVENT_LINES_ARTIFACT}" "${CREDENTIAL_PROXY_EVENT_FIELD}" \
    "${CREDENTIAL_PROXY_KEPT_EVENT}" "${CREDENTIAL_PROXY_EVENT_LINES_MAX}" \
    || echo "note: no credential-proxy event lines kept from this read" >&2
  return 0
}

# ─── Credential-proxy evidence (runs on PASS as well as on failure) ──────────
# The CREDENTIAL_PROXY_ constants above say what and why. Same contract as
# collect_gateway_log: every command ends in `|| true`, so `$?` is left for
# the dumper; pinned to AGENT_CLUSTER_CONTEXT for the same reason; once per
# process, so the eval's capture is the one kept when the trap or the failure
# dumper calls again. An install without
# the Deployment is a note, not a failure: the note is the log artifact's
# content, so the file says why it holds nothing, and no scrape is attempted.
CREDENTIAL_PROXY_EVIDENCE_COLLECTED=""
collect_credential_proxy_evidence() {
  [ -z "${CREDENTIAL_PROXY_EVIDENCE_COLLECTED:-}" ] || return 0
  CREDENTIAL_PROXY_EVIDENCE_COLLECTED=1
  local artifact_dir="${ARTIFACTS:-/tmp/artifacts}"
  local ns="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}"
  local log="${artifact_dir}/${CREDENTIAL_PROXY_LOG_ARTIFACT}"
  local metrics="${artifact_dir}/${CREDENTIAL_PROXY_METRICS_ARTIFACT}"
  local kctl=(kubectl)
  if [ -n "${AGENT_CLUSTER_CONTEXT:-}" ]; then
    kctl+=(--context "${AGENT_CLUSTER_CONTEXT}")
  fi
  mkdir -p "${artifact_dir}" || true
  local found=""
  if ! found=$("${kctl[@]}" get "${CREDENTIAL_PROXY_DEPLOYMENT}" -n "${ns}" -o name \
    --request-timeout="${CREDENTIAL_PROXY_REQUEST_TIMEOUT}" 2>&1); then
    echo "note: no credential-proxy evidence for this run: ${CREDENTIAL_PROXY_DEPLOYMENT} in ${ns} could not be read: ${found//$'\n'/ }" \
      | tee "${log}" || true
    return 0
  fi
  "${kctl[@]}" logs "${CREDENTIAL_PROXY_DEPLOYMENT}" -c "${CREDENTIAL_PROXY_CONTAINER}" -n "${ns}" \
    --tail="${CREDENTIAL_PROXY_LOG_TAIL_LINES}" 2>&1 \
    | last_bytes "${CREDENTIAL_PROXY_LOG_MAX_BYTES}" "${log}" || true
  # The kept event's lines since the last repetition's read, which this tail
  # still holds.
  keep_credential_proxy_event_lines "${log}"
  local bound=(timeout --foreground "${CREDENTIAL_PROXY_SCRAPE_BOUND_SECONDS}")
  command -v timeout >/dev/null 2>&1 || bound=()
  local scrape_status=0
  ${bound[@]+"${bound[@]}"} "${kctl[@]}" exec "${CREDENTIAL_PROXY_DEPLOYMENT}" -c "${CREDENTIAL_PROXY_CONTAINER}" -n "${ns}" -- \
    python3 -c "${CREDENTIAL_PROXY_METRICS_SCRAPE}" > "${metrics}" 2>&1 || scrape_status=$?
  # A scrape that did not complete leaves whatever reached the file, often
  # nothing; the note says so, and names the bound when that is what ended it.
  if [ "${scrape_status}" -ne 0 ]; then
    local why="exited ${scrape_status}"
    [ "${scrape_status}" -eq "${CREDENTIAL_PROXY_SCRAPE_TIMEOUT_STATUS}" ] && why="timed out after ${CREDENTIAL_PROXY_SCRAPE_BOUND_SECONDS}s"
    echo "note: the metrics scrape ${why}; the series above, if any, are what reached this file before that" >> "${metrics}" || true
  fi
}

# ─── Per-repetition forge rate-limit extract (#8277) ─────────────────────────
# extract_rep_forge_rate_limits <run-dir> <start-ms> <end-ms> writes, into one
# repetition's run directory, the credential proxy's own record of the forge
# refusing the GitHub App installation on its rate limit inside that
# repetition's window (CREDENTIAL_PROXY_RATE_LIMIT_FILE). The grader's
# forge-infrastructure carve-out reads the refusal from the trajectory and the
# reply, both written inside the agent's sandbox; the broker's log is written
# outside it, so the carve-out also needs a matching line here
# (_credential_proxy_recorded_the_rate_limit_on in
# bench/kube_agents_bench/scoring.py). It is a time-window match: units run
# in parallel against one broker, so a refusal in the window
# may be another case's. Each entry carries the repositories the refused mint
# named, when the helper output the broker kept still holds them (it keeps the
# last FORGE_HELPER_LOG_DETAIL_CHARS), so an empty list means "not known", not
# "another repository".
#
# A line counts only when the broker's own logger wrote it at WARNING, its
# message opens with the broker's helper-failure prefix ("github <action>
# exited <n>: ") and carries the rate-limit marker: a marker echoed inside
# some other line, such as a command's error text, does not.
#
# Run by the unit as its repetition finishes (hack/ci-eval-pr.sh
# run_one_unit), while the window is still in the broker's current log and
# outside the grading lock. Only the matching lines' timestamps, helper action
# and repository names are written, never a slice of the log or any message
# text: the broker's log is an artifact-leak surface. (The same read feeds the
# job's event-line artifact, outside the run directory:
# keep_credential_proxy_event_lines above.) The read starts
# CREDENTIAL_PROXY_RATE_LIMIT_LOOKBACK_SECONDS before the window, so
# `covered` can say whether the log reaches back past its start (false after
# a broker restart or a log rotation inside the window); `log_truncated` says
# the read hit its byte cap. A read that failed writes `collected: false` with
# kubectl's exit status and nothing else, and a read that timed out stops the
# job's later reads (the unreachable marker in CREDENTIAL_PROXY_RATE_LIMIT_SKIP_FILE,
# when the caller sets it). No file, an unparsable one, or `collected: false`
# means no corroboration. Each extract prints one summary line (counts only) for
# the repetition's log, so a run's artifacts show it ran (the event-line keep
# adds a line of its own when it finds new lines). The file is replaced atomically (os.replace swaps a
# link at its name rather than writing through it). Never fails the caller.
extract_rep_forge_rate_limits() {
  local run_dir="$1" start_ms="$2" end_ms="$3"
  [ -n "${run_dir}" ] && [ -d "${run_dir}" ] || return 0
  case "${start_ms}${end_ms}" in *[!0-9]* | "") return 0 ;; esac
  [ "${start_ms}" -gt 0 ] && [ "${end_ms}" -gt "${start_ms}" ] || return 0
  local out="${run_dir}/${CREDENTIAL_PROXY_RATE_LIMIT_FILE}"
  rm -f "${out}" "${out}.tmp" 2>/dev/null || true
  local skip="${CREDENTIAL_PROXY_RATE_LIMIT_SKIP_FILE:-}"
  local ns="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}"
  local kctl=(kubectl)
  if [ -n "${AGENT_CLUSTER_CONTEXT:-}" ]; then
    kctl+=(--context "${AGENT_CLUSTER_CONTEXT}")
  fi
  local bound=(timeout -k 5 --foreground "${CREDENTIAL_PROXY_RATE_LIMIT_BOUND_SECONDS}")
  command -v timeout >/dev/null 2>&1 || bound=()
  local since status=0 logs
  since="$(date -u -d "@$((start_ms / 1000 - CREDENTIAL_PROXY_RATE_LIMIT_LOOKBACK_SECONDS))" +%Y-%m-%dT%H:%M:%SZ)" || return 0
  logs="$(mktemp)" || return 0
  if [ -n "${skip}" ] && [ -e "${skip}" ]; then
    status="${CREDENTIAL_PROXY_SCRAPE_TIMEOUT_STATUS}"
  else
    ${bound[@]+"${bound[@]}"} "${kctl[@]}" logs "${CREDENTIAL_PROXY_DEPLOYMENT}" -c "${CREDENTIAL_PROXY_CONTAINER}" \
      -n "${ns}" --since-time="${since}" --limit-bytes="${CREDENTIAL_PROXY_RATE_LIMIT_MAX_BYTES}" \
      --request-timeout="${CREDENTIAL_PROXY_REQUEST_TIMEOUT}" > "${logs}" 2>/dev/null || status=$?
    if [ "${status}" -eq "${CREDENTIAL_PROXY_SCRAPE_TIMEOUT_STATUS}" ] && [ -n "${skip}" ]; then
      : > "${skip}" 2>/dev/null || true
    fi
  fi
  python3 -c '
import datetime, json, os, re, sys
logs, out, start, end, status, marker, cap, limit = sys.argv[1:9]
start, end, status, cap, limit = int(start), int(end), int(status), int(cap), int(limit)
prefix = re.compile(r"github ([a-z -]+) exited [0-9]+: ")
def stamp_ms(entry):
    stamp = datetime.datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("no zone")
    return int(stamp.timestamp() * 1000)
record = {"version": 1, "collected": status == 0, "window_ms": [start, end]}
if status:
    record["kubectl_exit"] = status
else:
    refusals, truncated, earliest = [], False, None
    with open(logs, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
                ms = stamp_ms(entry)
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if earliest is None:
                earliest = ms
            if marker not in line or not start <= ms <= end:
                continue
            message = entry.get("message")
            if entry.get("logger") != "credential-proxy" or entry.get("severity") != "WARNING":
                continue
            if not isinstance(message, str) or marker not in message:
                continue
            action = prefix.match(message)
            if action is None:
                continue
            if len(refusals) == cap:
                truncated = True
                break
            repos = re.search(r"repositories: \[([^\]]*)\]", message)
            names = re.findall(r"[A-Za-z0-9._-]+", repos.group(1)) if repos else []
            refusals.append({"timestamp": entry["timestamp"], "action": action.group(1), "repositories": names})
    record["covered"] = earliest is not None and earliest <= start
    record["log_truncated"] = os.path.getsize(logs) >= limit
    record["refusals"] = refusals
    record["truncated"] = truncated
with open(out + ".tmp", "x", encoding="utf-8") as handle:
    json.dump(record, handle, indent=2)
    handle.write("\n")
os.replace(out + ".tmp", out)
print("credential-proxy rate-limit extract: collected=%s refusals=%d covered=%s" % (
    str(record["collected"]).lower(), len(record.get("refusals", [])), str(record.get("covered", False)).lower()))
' "${logs}" "${out}" "${start_ms}" "${end_ms}" "${status}" \
    "${CREDENTIAL_PROXY_RATE_LIMIT_MARKER}" "${CREDENTIAL_PROXY_RATE_LIMIT_MAX}" \
    "${CREDENTIAL_PROXY_RATE_LIMIT_MAX_BYTES}" \
    || { rm -f "${out}.tmp" 2>/dev/null; echo "note: no credential-proxy rate-limit extract for ${run_dir}" >&2; }
  # The same read feeds the job's event-line artifact: it is earlier than the
  # trap's, so it can hold a line the trap's tail has lost. Whatever the read's
  # status: the keep takes whole JSON lines of its one event and nothing else,
  # so what a read that failed part-way did return is still worth keeping.
  keep_credential_proxy_event_lines "${logs}"
  rm -f "${logs}"
  return 0
}

# ─── Inference-replay shadow mode: the switch and the job's tags ──────────────
# Reads EVAL_REPLAY_SHADOW (true or false, default true) and sets
# REPLAY_SHADOW_ACTIVE to true or false; when true, also REPLAY_SHADOW_BUCKET,
# REPLAY_SHADOW_KIND, REPLAY_SHADOW_PROJECT, REPLAY_SHADOW_BUILD and
# REPLAY_SHADOW_PR. Returns 1, with the reason on stderr, for a setting the run
# must not go ahead with; the deploy stops on it, the eval only warns.
#
# The job kind comes from Prow's JOB_TYPE: a presubmit is `presubmit` and
# needs PULL_NUMBER; a periodic or postsubmit is `nightly` when gcloud's active
# account, the one the collector uploads as, is REPLAY_SHADOW_NIGHTLY_RECORDER
# and no impersonation or token override is set, and `nightly-untrusted`
# otherwise, including when either can't be read. A wrong `nightly-untrusted`
# costs that night's trusted data (it still records, as untrusted); a wrong
# `nightly` would let pull-request code's account into nightly/, which IAM
# refuses. The deploy decides; the eval's collector uploads under the kind the
# deploy stamped on the proxy (start_replay_shadow_collector). A batch run (Tide
# testing several pull requests merged together) belongs to no one pull
# request and is no nightly, so it runs without the proxy, with a warning,
# rather than failing a merge. A release-candidate run (RC_COMMIT_SHA) is
# refused: that path builds no images, so there is no proxy image. Outside
# Prow, where JOB_TYPE is unset, EVAL_REPLAY_SHADOW_JOB_KIND names the kind;
# inside it, setting that too is refused, so a presubmit cannot be filed as a
# nightly. A `nightly` named there gets the same account check. BUILD_ID names
# the run, as it does every Prow job.
#
# Each of those refusals holds only when EVAL_REPLAY_SHADOW=true was set: left
# at its default, a run the proxy cannot serve (a release candidate, a run
# outside Prow without a kind, a Prow job missing its tags) goes without it,
# with a note, so turning the default on breaks no path that never asked.
#
# It also sets REPLAY_SHADOW_MODE (shadow, record or replay) and, for the two
# that touch the shared cache, REPLAY_CACHE_BUCKET (EVAL_REPLAY_CACHE_BUCKET,
# default kube-agents-replay-cache):
# - replay, on the replay lane only (EVAL_REPLAY_LANE=true): a periodic, or
#   outside Prow EVAL_REPLAY_SHADOW_JOB_KIND=replay-lane, with no pull-request
#   ref set (REPLAY_SHADOW_PULL_REFS), so the proxy and the scripts it runs are
#   main's (eval-design.md, "The proxy can't come from the pull request").
#   Filed as replay-lane. Asked for by name, so every refusal is an error;
#   there is no default to fall back to.
# - record, on a periodic (REPLAY_RECORD_JOB_TYPE) whose uploads run as
#   REPLAY_SHADOW_NIGHTLY_RECORDER with no impersonation or token override,
#   unless EVAL_REPLAY_RECORD=false. Anything else stays in shadow mode with a
#   note; EVAL_REPLAY_RECORD=true makes that an error instead. A postsubmit or
#   a presubmit never records, and a batch run gets no proxy at all.
#   EVAL_REPLAY_RERECORD=true (_resolve_replay_rerecord) records the same way
#   and makes every path that would not record an error.
# - shadow, otherwise. EVAL_REPLAY_PRESUBMIT=true on a pull request's run
#   (_resolve_replay_presubmit, every refusal an error) sets
#   REPLAY_PRESUBMIT_ACTIVE and leaves the mode shadow here:
#   resolve_replay_presubmit_cases turns it to replay once it has read a
#   non-empty case list from PULL_BASE_SHA.
_replay_shadow_unusable() {
  if [ "${REPLAY_SHADOW_EXPLICIT}" = "true" ]; then
    echo "ERROR: EVAL_REPLAY_SHADOW=true $1" >&2
    return 1
  fi
  echo "Shadow replay proxy: not on this run ($1); EVAL_REPLAY_SHADOW=true would make that an error." >&2
  return 0
}

# The account gcloud's uploads run as: its active account, which on a Prow pod
# is the job's Kubernetes service account's Workload Identity binding, read
# from the metadata server. When that can't be stated (no gcloud, a property
# that can't be read, an impersonation or token override set, no active
# account, a failed `gcloud auth list`), a reason in parentheses instead, which
# never equals an account.
_replay_shadow_upload_identity() {
  if ! command -v gcloud >/dev/null 2>&1; then
    echo "(no gcloud on PATH)"
    return 0
  fi
  local property value account
  for property in "${REPLAY_SHADOW_GCLOUD_IDENTITY_OVERRIDES[@]}"; do
    if ! value="$(gcloud config get-value "${property}" 2>/dev/null)"; then
      echo "(gcloud could not read ${property})"
      return 0
    fi
    if [ -n "${value}" ]; then
      echo "(${property} is set, so gcloud does not upload as its active account)"
      return 0
    fi
  done
  if ! account="$(gcloud auth list --filter=status:ACTIVE --format='value(account)' --limit=1 2>/dev/null)"; then
    echo "(gcloud auth list failed)"
    return 0
  fi
  echo "${account:-(no active gcloud account)}"
}

# Prints one variable ($2) of the proxy container on REPLAY_SHADOW_DEPLOYMENT
# in namespace $1, as hack/ci-deploy.sh installed it: empty when the Deployment
# was read and the variable is not set. Returns 1, printing nothing, when the
# Deployment can't be read, so a caller tells "not set" from "unknown" by the
# status. (gke-labs/kube-agents#4982 reads REPLAY_JOB_KIND back the same way.)
_replay_shadow_deployed_env() {
  local jsonpath="{.spec.template.spec.containers[?(@.name==\"${REPLAY_SHADOW_CONTAINER}\")].env[?(@.name==\"$2\")].value}"
  kubectl ${AGENT_CLUSTER_CONTEXT:+--context "${AGENT_CLUSTER_CONTEXT}"} --request-timeout="${REPLAY_SHADOW_KUBECTL_TIMEOUT}" \
    -n "$1" get deployment "${REPLAY_SHADOW_DEPLOYMENT}" -o "jsonpath=${jsonpath}" 2>/dev/null
}

# The mode the proxy was installed in: its REPLAY_MODE, or shadow when the
# chart left the variable out (it renders it only for record and replay).
# Returns 1, printing nothing, when the Deployment can't be read.
_replay_shadow_deployed_mode() {
  local value
  value="$(_replay_shadow_deployed_env "$1" "${REPLAY_SHADOW_PROXY_MODE_VAR}")" || return 1
  echo "${value:-${REPLAY_MODE_SHADOW}}"
}

# The replay lane's half of resolve_replay_shadow: every refusal an error.
_resolve_replay_lane() {
  local ref
  if [ "${EVAL_REPLAY_SHADOW:-}" = "false" ]; then
    echo "ERROR: EVAL_REPLAY_LANE=true replays through the proxy, which EVAL_REPLAY_SHADOW=false turns off." >&2
    return 1
  fi
  if [ -n "${RC_COMMIT_SHA:-}" ]; then
    echo "ERROR: EVAL_REPLAY_LANE=true on a release-candidate run (RC_COMMIT_SHA is set): that path builds no proxy image." >&2
    return 1
  fi
  for ref in "${REPLAY_SHADOW_PULL_REFS[@]}"; do
    if [ -n "${!ref:-}" ]; then
      echo "ERROR: EVAL_REPLAY_LANE=true with ${ref} set: the lane serves saved answers, so its proxy and scripts must be main's, never a pull request's (examples/inference-replay/eval-design.md, \"The proxy can't come from the pull request\")." >&2
      return 1
    fi
  done
  case "${JOB_TYPE:-}" in
  periodic)
    if [ -n "${EVAL_REPLAY_SHADOW_JOB_KIND:-}" ]; then
      echo "ERROR: EVAL_REPLAY_SHADOW_JOB_KIND is for runs outside Prow; under Prow the kind comes from JOB_TYPE (${JOB_TYPE})." >&2
      return 1
    fi
    ;;
  "")
    if [ "${EVAL_REPLAY_SHADOW_JOB_KIND:-}" != "${REPLAY_SHADOW_KIND_REPLAY_LANE}" ]; then
      echo "ERROR: EVAL_REPLAY_LANE=true outside Prow (JOB_TYPE unset) needs EVAL_REPLAY_SHADOW_JOB_KIND=${REPLAY_SHADOW_KIND_REPLAY_LANE}, not '${EVAL_REPLAY_SHADOW_JOB_KIND:-}'." >&2
      return 1
    fi
    ;;
  *)
    echo "ERROR: EVAL_REPLAY_LANE=true runs only as a periodic on main, not with JOB_TYPE='${JOB_TYPE}'." >&2
    return 1
    ;;
  esac
  if ! [[ "${BUILD_ID:-}" =~ ${REPLAY_SHADOW_BUILD_RE} ]]; then
    echo "ERROR: EVAL_REPLAY_LANE=true needs BUILD_ID (letters, digits, '.', '_', '-'), which names the run in the bucket; got '${BUILD_ID:-}'." >&2
    return 1
  fi
  if [ -z "${PROJECT_ID:-}" ]; then
    echo "ERROR: EVAL_REPLAY_LANE=true needs PROJECT_ID, the eval project every line is tagged with." >&2
    return 1
  fi
  return 0
}

# The cache bucket, checked as the shadow bucket is; prints it.
_replay_cache_bucket() {
  local bucket="${EVAL_REPLAY_CACHE_BUCKET:-${REPLAY_CACHE_DEFAULT_BUCKET}}"
  if ! [[ "${bucket}" =~ ${REPLAY_SHADOW_BUCKET_RE} ]]; then
    echo "ERROR: EVAL_REPLAY_CACHE_BUCKET='${bucket}' is not a bucket name (3-63 lowercase letters, digits, '-', '_' or '.'; no gs:// and no path)." >&2
    return 1
  fi
  echo "${bucket}"
}

# The presubmit replay switch's half of resolve_replay_shadow: what
# EVAL_REPLAY_PRESUBMIT=true needs, every refusal an error, since a job that
# sets it asked for replay by name. It replays only on a pull request's run,
# with the proxy and scripts built from PULL_BASE_SHA, never beside the lane,
# never recording, and only with the eval run tags REPLAY_SERVE_CASES matches.
# A batch run is the exception: it belongs to no one pull request, so the
# switch changes nothing there and resolve_replay_shadow leaves it without a
# proxy, as it does with the switch off.
_resolve_replay_presubmit() {
  local ref
  [ "${JOB_TYPE:-}" != "${REPLAY_PRESUBMIT_BATCH_JOB_TYPE}" ] || return 0
  if [ "${EVAL_REPLAY_LANE:-false}" = "true" ]; then
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true with EVAL_REPLAY_LANE=true: the lane replays on main and gates nothing, a presubmit replays on its pull request's base; set one." >&2
    return 1
  fi
  if [ "${EVAL_REPLAY_RECORD:-}" = "true" ]; then
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true with EVAL_REPLAY_RECORD=true: a pull request's run never writes the shared replay cache." >&2
    return 1
  fi
  if [ "${EVAL_REPLAY_SHADOW:-}" = "false" ]; then
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true replays through the proxy, which EVAL_REPLAY_SHADOW=false turns off." >&2
    return 1
  fi
  if [ -n "${RC_COMMIT_SHA:-}" ]; then
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true on a release-candidate run (RC_COMMIT_SHA is set): that path builds no proxy image and has no pull request." >&2
    return 1
  fi
  case "${JOB_TYPE:-}" in
  presubmit) ;;
  "")
    if [ "${EVAL_REPLAY_SHADOW_JOB_KIND:-}" != "${REPLAY_SHADOW_KIND_PRESUBMIT}" ]; then
      echo "ERROR: EVAL_REPLAY_PRESUBMIT=true outside Prow (JOB_TYPE unset) needs EVAL_REPLAY_SHADOW_JOB_KIND=${REPLAY_SHADOW_KIND_PRESUBMIT}, not '${EVAL_REPLAY_SHADOW_JOB_KIND:-}'." >&2
      return 1
    fi
    ;;
  *)
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true runs only on a pull request's run (JOB_TYPE=presubmit), not with JOB_TYPE='${JOB_TYPE}'." >&2
    return 1
    ;;
  esac
  if ! [[ "${PULL_NUMBER:-}" =~ ${REPLAY_SHADOW_PR_RE} ]]; then
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true needs PULL_NUMBER, a pull request number, not '${PULL_NUMBER:-}'." >&2
    return 1
  fi
  for ref in PULL_BASE_SHA PULL_PULL_SHA; do
    if ! [[ "${!ref:-}" =~ ${REPLAY_COMMIT_RE} ]]; then
      echo "ERROR: EVAL_REPLAY_PRESUBMIT=true needs ${ref}, a full commit SHA; got '${!ref:-}'." >&2
      return 1
    fi
  done
  if [ "${EVAL_REPLAY_PROXY_FROM_BASE:-${REPLAY_PROXY_FROM_BASE_DEFAULT}}" != "true" ]; then
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true needs EVAL_REPLAY_PROXY_FROM_BASE=true: a proxy that serves saved answers is built from PULL_BASE_SHA, never the pull request (examples/inference-replay/eval-design.md, \"The proxy can't come from the pull request\")." >&2
    return 1
  fi
  if [ "${EVAL_RUN_TAGS:-true}" = "false" ]; then
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true with EVAL_RUN_TAGS=false: replay serves only requests whose eval run tag names a listed case." >&2
    return 1
  fi
  if ! [[ "${BUILD_ID:-}" =~ ${REPLAY_SHADOW_BUILD_RE} ]]; then
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true needs BUILD_ID (letters, digits, '.', '_', '-'), which names the run in the bucket; got '${BUILD_ID:-}'." >&2
    return 1
  fi
  if [ -z "${PROJECT_ID:-}" ]; then
    echo "ERROR: EVAL_REPLAY_PRESUBMIT=true needs PROJECT_ID, the eval project every line is tagged with." >&2
    return 1
  fi
  return 0
}

# The re-record switch's half of resolve_replay_shadow: what
# EVAL_REPLAY_RERECORD=true needs before the nightly's own checks run, every
# refusal an error. resolve_replay_shadow then refuses any run that does not
# resolve to record mode (an untrusted identity, an override), rather than
# letting it fall back to shadow with a note.
_resolve_replay_rerecord() {
  local ref
  if [ "${EVAL_REPLAY_PRESUBMIT:-${REPLAY_PRESUBMIT_DEFAULT}}" = "true" ]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true with EVAL_REPLAY_PRESUBMIT=true: a re-record writes the shared replay cache, and a pull request's run never does." >&2
    return 1
  fi
  if [ "${EVAL_REPLAY_LANE:-false}" = "true" ]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true with EVAL_REPLAY_LANE=true: the lane replays, a re-record records; set one." >&2
    return 1
  fi
  if [ "${EVAL_REPLAY_RECORD:-}" = "false" ] || [ "${EVAL_REPLAY_SHADOW:-}" = "false" ]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true records through the proxy, which EVAL_REPLAY_RECORD=false or EVAL_REPLAY_SHADOW=false turns off." >&2
    return 1
  fi
  if [ "${EVAL_FRONT_DOOR:-platform}" = "session" ]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true with EVAL_FRONT_DOOR=session: a front-door A/B run never records into the shared replay cache." >&2
    return 1
  fi
  if [ -n "${RC_COMMIT_SHA:-}" ]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true on a release-candidate run (RC_COMMIT_SHA is set): that path builds no proxy image." >&2
    return 1
  fi
  if [ "${JOB_TYPE:-}" != "${REPLAY_RECORD_JOB_TYPE}" ]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true runs only as a ${REPLAY_RECORD_JOB_TYPE} on main, not with JOB_TYPE='${JOB_TYPE:-}'." >&2
    return 1
  fi
  if [ "${JOB_NAME:-}" != "${REPLAY_RERECORD_JOB_NAME}" ]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true runs only as ${REPLAY_RERECORD_JOB_NAME}, the job fetch_cache.py keeps out of every night, not JOB_NAME='${JOB_NAME:-}'." >&2
    return 1
  fi
  for ref in "${REPLAY_SHADOW_PULL_REFS[@]}"; do
    if [ -n "${!ref:-}" ]; then
      echo "ERROR: EVAL_REPLAY_RERECORD=true with ${ref} set: a re-record writes the shared replay cache, so it runs main's code, never a pull request's." >&2
      return 1
    fi
  done
  return 0
}

# check_replay_rerecord_checkout <repo>: under EVAL_REPLAY_RERECORD=true, that
# the checkout's HEAD is main or an ancestor of it (main may have moved since
# the clone), against main fetched from REPLAY_RERECORD_MAIN_URL, never the
# checkout's own remotes or branch names. A no-op otherwise. Returns 1, with
# the reason, when HEAD is off main's history or main cannot be fetched.
check_replay_rerecord_checkout() {
  [ "${EVAL_REPLAY_RERECORD:-${REPLAY_RERECORD_DEFAULT}}" = "true" ] || return 0
  local repo="$1" head tip
  head="$(git -C "${repo}" rev-parse --verify --quiet "HEAD^{commit}" 2>/dev/null)" || head=""
  if ! [[ "${head}" =~ ${REPLAY_COMMIT_RE} ]]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true: git names no commit for the checkout at '${repo}'." >&2
    return 1
  fi
  tip="$(_replay_rerecord_main_tip "${repo}")" || tip=""
  if ! [[ "${tip}" =~ ${REPLAY_COMMIT_RE} ]]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true: could not fetch ${REPLAY_RERECORD_MAIN_REF} from ${REPLAY_RERECORD_MAIN_URL}, so the checkout ${head} cannot be shown to be main's." >&2
    return 1
  fi
  if ! git -C "${repo}" merge-base --is-ancestor "${head}" "${tip}" 2>/dev/null; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true: the checkout ${head} is not on main's history (main is ${tip}); a re-record records main's code only." >&2
    return 1
  fi
  echo "Re-record: the checkout ${head} is on main's history (main is ${tip})."
  return 0
}

# Fetches REPLAY_RERECORD_MAIN_REF from REPLAY_RERECORD_MAIN_URL into the
# repository at $1 and prints the commit it names; returns 1 when the fetch fails.
_replay_rerecord_main_tip() {
  git -C "$1" fetch --quiet --no-tags "${REPLAY_RERECORD_MAIN_URL}" "${REPLAY_RERECORD_MAIN_REF}" >/dev/null 2>&1 || return 1
  git -C "$1" rev-parse --verify --quiet "FETCH_HEAD^{commit}"
}

# The kind hack/ci-deploy.sh stamped on the proxy (REPLAY_SHADOW_PROXY_KIND_VAR on
# REPLAY_SHADOW_DEPLOYMENT), or nothing when it can't be read.
_replay_shadow_deployed_kind() {
  _replay_shadow_deployed_env "$1" "${REPLAY_SHADOW_PROXY_KIND_VAR}" || true
}

resolve_replay_shadow() {
  REPLAY_SHADOW_ACTIVE="false"
  REPLAY_SHADOW_BUCKET=""
  REPLAY_SHADOW_KIND=""
  REPLAY_SHADOW_PROJECT=""
  REPLAY_SHADOW_BUILD=""
  REPLAY_SHADOW_PR=""
  REPLAY_SHADOW_MODE="${REPLAY_MODE_SHADOW}"
  REPLAY_CACHE_BUCKET=""
  REPLAY_PRESUBMIT_ACTIVE="false"
  REPLAY_PRESUBMIT_CASES=""
  REPLAY_SHADOW_EXPLICIT="false"
  [ -z "${EVAL_REPLAY_SHADOW:-}" ] || REPLAY_SHADOW_EXPLICIT="true"
  case "${EVAL_REPLAY_LANE:-false}" in
  true | false) ;;
  *)
    echo "ERROR: EVAL_REPLAY_LANE='${EVAL_REPLAY_LANE}' must be true or false." >&2
    return 1
    ;;
  esac
  # A re-record asked for the proxy by name: every path that would go without
  # it (a missing tag) is an error, as under EVAL_REPLAY_SHADOW=true.
  case "${EVAL_REPLAY_RERECORD:-${REPLAY_RERECORD_DEFAULT}}" in
  false) ;;
  true)
    _resolve_replay_rerecord || return 1
    REPLAY_SHADOW_EXPLICIT="true"
    ;;
  *)
    echo "ERROR: EVAL_REPLAY_RERECORD='${EVAL_REPLAY_RERECORD}' must be true or false." >&2
    return 1
    ;;
  esac
  case "${EVAL_REPLAY_PRESUBMIT:-${REPLAY_PRESUBMIT_DEFAULT}}" in
  false) ;;
  true) _resolve_replay_presubmit || return 1 ;;
  *)
    echo "ERROR: EVAL_REPLAY_PRESUBMIT='${EVAL_REPLAY_PRESUBMIT}' must be true or false." >&2
    return 1
    ;;
  esac
  case "${EVAL_REPLAY_RECORD:-${REPLAY_RECORD_DEFAULT}}" in
  true | false) ;;
  *)
    echo "ERROR: EVAL_REPLAY_RECORD='${EVAL_REPLAY_RECORD}' must be true or false." >&2
    return 1
    ;;
  esac
  case "${EVAL_REPLAY_SHADOW:-${REPLAY_SHADOW_DEFAULT}}" in
  false)
    if [ "${EVAL_REPLAY_LANE:-false}" = "true" ]; then
      _resolve_replay_lane
      return
    fi
    return 0
    ;;
  true) ;;
  *)
    echo "ERROR: EVAL_REPLAY_SHADOW='${EVAL_REPLAY_SHADOW}' must be true or false." >&2
    return 1
    ;;
  esac
  if [ "${EVAL_REPLAY_LANE:-false}" = "true" ]; then
    local lane_bucket="${EVAL_REPLAY_SHADOW_BUCKET:-${REPLAY_SHADOW_DEFAULT_BUCKET}}" cache_bucket
    if ! [[ "${lane_bucket}" =~ ${REPLAY_SHADOW_BUCKET_RE} ]]; then
      echo "ERROR: EVAL_REPLAY_SHADOW_BUCKET='${lane_bucket}' is not a bucket name (3-63 lowercase letters, digits, '-', '_' or '.'; no gs:// and no path)." >&2
      return 1
    fi
    _resolve_replay_lane || return 1
    cache_bucket="$(_replay_cache_bucket)" || return 1
    REPLAY_SHADOW_ACTIVE="true"
    REPLAY_SHADOW_BUCKET="${lane_bucket}"
    REPLAY_SHADOW_KIND="${REPLAY_SHADOW_KIND_REPLAY_LANE}"
    REPLAY_SHADOW_PROJECT="${PROJECT_ID}"
    REPLAY_SHADOW_BUILD="${BUILD_ID}"
    REPLAY_SHADOW_PR=""
    REPLAY_SHADOW_MODE="${REPLAY_MODE_REPLAY}"
    REPLAY_CACHE_BUCKET="${cache_bucket}"
    return 0
  fi
  if [ "${EVAL_REPLAY_SHADOW_JOB_KIND:-}" = "${REPLAY_SHADOW_KIND_REPLAY_LANE}" ]; then
    echo "ERROR: EVAL_REPLAY_SHADOW_JOB_KIND=${REPLAY_SHADOW_KIND_REPLAY_LANE} is the replay lane's, which EVAL_REPLAY_LANE=true turns on." >&2
    return 1
  fi
  if [ -n "${RC_COMMIT_SHA:-}" ]; then
    _replay_shadow_unusable "on a release-candidate run (RC_COMMIT_SHA is set): that path installs published images and builds none, so there is no shadow proxy image to install"
    return
  fi
  local bucket="${EVAL_REPLAY_SHADOW_BUCKET:-${REPLAY_SHADOW_DEFAULT_BUCKET}}"
  if ! [[ "${bucket}" =~ ${REPLAY_SHADOW_BUCKET_RE} ]]; then
    echo "ERROR: EVAL_REPLAY_SHADOW_BUCKET='${bucket}' is not a bucket name (3-63 lowercase letters, digits, '-', '_' or '.'; no gs:// and no path)." >&2
    return 1
  fi
  local kind=""
  case "${JOB_TYPE:-}" in
  presubmit) kind="${REPLAY_SHADOW_KIND_PRESUBMIT}" ;;
  periodic | postsubmit) kind="${REPLAY_SHADOW_KIND_NIGHTLY}" ;;
  batch)
    echo "Shadow replay proxy: not on this run (a batch run belongs to no one pull request and is not a nightly)." >&2
    return 0
    ;;
  "")
    kind="${EVAL_REPLAY_SHADOW_JOB_KIND:-}"
    case "${kind}" in
    "${REPLAY_SHADOW_KIND_PRESUBMIT}" | "${REPLAY_SHADOW_KIND_NIGHTLY}" | "${REPLAY_SHADOW_KIND_NIGHTLY_UNTRUSTED}") ;;
    *)
      _replay_shadow_unusable "outside Prow (JOB_TYPE unset) needs EVAL_REPLAY_SHADOW_JOB_KIND set to ${REPLAY_SHADOW_KIND_PRESUBMIT}, ${REPLAY_SHADOW_KIND_NIGHTLY} or ${REPLAY_SHADOW_KIND_NIGHTLY_UNTRUSTED}, not '${kind}'"
      return
      ;;
    esac
    ;;
  *)
    _replay_shadow_unusable "with JOB_TYPE='${JOB_TYPE}', which is none of presubmit, periodic, postsubmit or batch"
    return
    ;;
  esac
  if [ -n "${JOB_TYPE:-}" ] && [ -n "${EVAL_REPLAY_SHADOW_JOB_KIND:-}" ]; then
    echo "ERROR: EVAL_REPLAY_SHADOW_JOB_KIND is for runs outside Prow; under Prow the kind comes from JOB_TYPE (${JOB_TYPE})." >&2
    return 1
  fi
  local pr=""
  if [ "${kind}" = "${REPLAY_SHADOW_KIND_PRESUBMIT}" ]; then
    pr="${PULL_NUMBER:-}"
    if ! [[ "${pr}" =~ ${REPLAY_SHADOW_PR_RE} ]]; then
      _replay_shadow_unusable "on a presubmit needs PULL_NUMBER, a pull request number, not '${pr}'"
      return
    fi
  fi
  if ! [[ "${BUILD_ID:-}" =~ ${REPLAY_SHADOW_BUILD_RE} ]]; then
    _replay_shadow_unusable "needs BUILD_ID (letters, digits, '.', '_', '-'), which names the run in the bucket; got '${BUILD_ID:-}'"
    return
  fi
  if [ -z "${PROJECT_ID:-}" ]; then
    _replay_shadow_unusable "needs PROJECT_ID, the eval project every line is tagged with"
    return
  fi
  if [ "${kind}" = "${REPLAY_SHADOW_KIND_NIGHTLY}" ]; then
    local identity
    identity="$(_replay_shadow_upload_identity)"
    if [ "${identity}" != "${REPLAY_SHADOW_NIGHTLY_RECORDER}" ]; then
      kind="${REPLAY_SHADOW_KIND_NIGHTLY_UNTRUSTED}"
      echo "Shadow replay proxy: this night's shadow data is filed as UNTRUSTED (${kind}/, never ${REPLAY_SHADOW_KIND_NIGHTLY}/), so no replay estimate takes an answer from it. Its uploads run as ${identity}; only ${REPLAY_SHADOW_NIGHTLY_RECORDER}, uploading as itself, files a trusted night." >&2
    fi
  fi
  local mode="${REPLAY_MODE_SHADOW}" cache_bucket=""
  # Record only on a trusted nightly: the account check above has already filed
  # anything else as nightly-untrusted. A run through the default session
  # (EVAL_FRONT_DOOR=session, #6539) never records: the replay lanes replay the
  # platform front door's recordings, and a session run's would mix into them.
  if [ "${EVAL_FRONT_DOOR:-platform}" = "session" ]; then
    if [ "${EVAL_REPLAY_RECORD:-}" = "true" ]; then
      echo "ERROR: EVAL_REPLAY_RECORD=true with EVAL_FRONT_DOOR=session: a front-door A/B run never records into the shared replay cache." >&2
      return 1
    fi
    echo "Replay proxy: shadow mode, not record: EVAL_FRONT_DOOR=session runs never record into the shared replay cache." >&2
  elif [ "${kind}" = "${REPLAY_SHADOW_KIND_NIGHTLY}" ] && [ "${EVAL_REPLAY_RECORD:-${REPLAY_RECORD_DEFAULT}}" = "true" ]; then
    if [ "${JOB_TYPE:-}" != "${REPLAY_RECORD_JOB_TYPE}" ]; then
      if [ -n "${EVAL_REPLAY_RECORD:-}" ]; then
        echo "ERROR: EVAL_REPLAY_RECORD=true on JOB_TYPE='${JOB_TYPE:-}': only a ${REPLAY_RECORD_JOB_TYPE} records into the shared replay cache." >&2
        return 1
      fi
      echo "Replay proxy: shadow mode, not record: only a ${REPLAY_RECORD_JOB_TYPE} records into the shared replay cache, not JOB_TYPE='${JOB_TYPE:-}'." >&2
    else
      cache_bucket="$(_replay_cache_bucket)" || return 1
      mode="${REPLAY_MODE_RECORD}"
    fi
  elif [ "${kind}" = "${REPLAY_SHADOW_KIND_NIGHTLY_UNTRUSTED}" ] && [ "${EVAL_REPLAY_RECORD:-${REPLAY_RECORD_DEFAULT}}" = "true" ]; then
    if [ -n "${EVAL_REPLAY_RECORD:-}" ]; then
      echo "ERROR: EVAL_REPLAY_RECORD=true on an untrusted nightly: only ${REPLAY_SHADOW_NIGHTLY_RECORDER}, uploading as itself, records into the shared replay cache." >&2
      return 1
    fi
    echo "Replay proxy: shadow mode, not record: an untrusted nightly never records into the shared replay cache." >&2
  elif [ "${kind}" != "${REPLAY_SHADOW_KIND_NIGHTLY}" ] && [ "${EVAL_REPLAY_RECORD:-}" = "true" ]; then
    echo "ERROR: EVAL_REPLAY_RECORD=true on a ${kind} run: only a trusted nightly records; a pull request's run never writes the shared replay cache." >&2
    return 1
  fi
  if [ "${EVAL_REPLAY_RERECORD:-${REPLAY_RERECORD_DEFAULT}}" = "true" ] && [ "${mode}" != "${REPLAY_MODE_RECORD}" ]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true, but this ${kind} run resolves to ${mode} mode (the line above says why); only ${REPLAY_SHADOW_NIGHTLY_RECORDER}, uploading as itself, records, and a re-record that records nothing would spend its lease for nothing." >&2
    return 1
  fi
  REPLAY_SHADOW_ACTIVE="true"
  REPLAY_SHADOW_BUCKET="${bucket}"
  REPLAY_SHADOW_KIND="${kind}"
  REPLAY_SHADOW_PROJECT="${PROJECT_ID}"
  REPLAY_SHADOW_BUILD="${BUILD_ID}"
  REPLAY_SHADOW_PR="${pr}"
  REPLAY_SHADOW_MODE="${mode}"
  REPLAY_CACHE_BUCKET="${cache_bucket}"
  if [ "${EVAL_REPLAY_PRESUBMIT:-${REPLAY_PRESUBMIT_DEFAULT}}" = "true" ] && [ "${kind}" = "${REPLAY_SHADOW_KIND_PRESUBMIT}" ]; then
    REPLAY_PRESUBMIT_ACTIVE="true"
  fi
  return 0
}

# Prints the entries of a roster file's text on stdin, the way
# scripts/eval_rosters.py's entries() reads them: `#` starts a comment, blank
# lines are skipped, each entry is trimmed.
_replay_roster_entries() {
  local line
  while IFS= read -r line || [ -n "${line}" ]; do
    line="${line%%#*}"
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    [ -z "${line}" ] || printf '%s\n' "${line}"
  done
}

# _replay_base_commit_present <repo> <sha>: makes sure the commit is in the
# checkout, fetching it from REPLAY_PROXY_BASE_REMOTE when it is not (a shallow
# clone). Returns 1, with the reason, when it cannot be had.
_replay_base_commit_present() {
  local repo="$1" sha="$2"
  if ! git -C "${repo}" cat-file -e "${sha}^{commit}" 2>/dev/null; then
    local depth=()
    [ "$(git -C "${repo}" rev-parse --is-shallow-repository 2>/dev/null)" != "true" ] || depth=(--depth=1)
    git -C "${repo}" fetch --quiet --no-tags ${depth[@]+"${depth[@]}"} "${REPLAY_PROXY_BASE_REMOTE}" "${sha}" || true
    if ! git -C "${repo}" cat-file -e "${sha}^{commit}" 2>/dev/null; then
      echo "ERROR: PULL_BASE_SHA=${sha} is not in this checkout and could not be fetched from ${REPLAY_PROXY_BASE_REMOTE}; the pull request's own files are not used instead." >&2
      return 1
    fi
  fi
  return 0
}

# resolve_replay_presubmit_cases <repo>: under REPLAY_PRESUBMIT_ACTIVE (set by
# resolve_replay_shadow), reads REPLAY_PRESUBMIT_CASES_FILE from PULL_BASE_SHA's
# tree, never the checkout, so a pull request cannot add itself, and checks
# each entry as the other roster files are checked: a case id, listed once, and
# in the base's REPLAY_PRESUBMIT_ROSTER_FILE. A non-empty list sets
# REPLAY_PRESUBMIT_CASES (comma-separated), REPLAY_SHADOW_MODE=replay and
# REPLAY_CACHE_BUCKET. An empty list, or a base that predates the file, leaves
# the proxy in shadow mode, with one line saying so. A no-op otherwise. Returns
# 1, with the reason, when the base cannot be read or an entry is refused.
resolve_replay_presubmit_cases() {
  local repo="$1" sha="${PULL_BASE_SHA:-}" listing roster entry cache_bucket
  local cases=()
  REPLAY_PRESUBMIT_CASES=""
  [ "${REPLAY_PRESUBMIT_ACTIVE:-false}" = "true" ] || return 0
  _replay_base_commit_present "${repo}" "${sha}" || return 1
  if ! git -C "${repo}" cat-file -e "${sha}:${REPLAY_PRESUBMIT_CASES_FILE}" 2>/dev/null; then
    echo "Replay in presubmits: PULL_BASE_SHA=${sha} has no ${REPLAY_PRESUBMIT_CASES_FILE}, so nothing is replayed; the proxy stays in shadow mode."
    return 0
  fi
  if ! listing="$(git -C "${repo}" show "${sha}:${REPLAY_PRESUBMIT_CASES_FILE}" | _replay_roster_entries)" \
    || ! roster="$(git -C "${repo}" show "${sha}:${REPLAY_PRESUBMIT_ROSTER_FILE}" | _replay_roster_entries)"; then
    echo "ERROR: could not read ${REPLAY_PRESUBMIT_CASES_FILE} and ${REPLAY_PRESUBMIT_ROSTER_FILE} at PULL_BASE_SHA=${sha}." >&2
    return 1
  fi
  while IFS= read -r entry; do
    [ -n "${entry}" ] || continue
    if ! [[ "${entry}" =~ ${REPLAY_PRESUBMIT_CASE_RE} ]]; then
      echo "ERROR: ${REPLAY_PRESUBMIT_CASES_FILE} at PULL_BASE_SHA=${sha}: '${entry}' is not a case id (one per line: a task's directory under bench/tasks/)." >&2
      return 1
    fi
    if ! grep -qxF -- "${REPLAY_PRESUBMIT_ROSTER_ENTRY_PREFIX}${entry}${REPLAY_PRESUBMIT_ROSTER_ENTRY_SUFFIX}" <<<"${roster}"; then
      echo "ERROR: ${REPLAY_PRESUBMIT_CASES_FILE} at PULL_BASE_SHA=${sha}: '${entry}' is not in ${REPLAY_PRESUBMIT_ROSTER_FILE}; only a case the presubmit runs is replayed." >&2
      return 1
    fi
    if [ "${#cases[@]}" -gt 0 ] && grep -qxF -- "${entry}" <<<"$(printf '%s\n' "${cases[@]}")"; then
      echo "ERROR: ${REPLAY_PRESUBMIT_CASES_FILE} at PULL_BASE_SHA=${sha}: '${entry}' is listed twice; a case is listed once." >&2
      return 1
    fi
    cases+=("${entry}")
  done <<< "${listing}"
  if [ "${#cases[@]}" -eq 0 ]; then
    echo "Replay in presubmits: ${REPLAY_PRESUBMIT_CASES_FILE} at PULL_BASE_SHA=${sha} lists no case, so nothing is replayed; the proxy stays in shadow mode."
    return 0
  fi
  cache_bucket="$(_replay_cache_bucket)" || return 1
  REPLAY_PRESUBMIT_CASES="$(IFS=,; echo "${cases[*]}")"
  REPLAY_SHADOW_MODE="${REPLAY_MODE_REPLAY}"
  REPLAY_CACHE_BUCKET="${cache_bucket}"
  echo "Replay in presubmits: the proxy replays the nightly's answers for ${#cases[@]} case(s) ${REPLAY_PRESUBMIT_CASES_FILE} lists at PULL_BASE_SHA=${sha}: ${REPLAY_PRESUBMIT_CASES}; every other request goes live."
  return 0
}

# The chart values that turn the proxy on, into REPLAY_SHADOW_HELM_ARGS, for
# the image at <repository>:<tag>. Empty unless resolve_replay_shadow left
# REPLAY_SHADOW_ACTIVE=true, so a run without the proxy installs exactly what
# it did before.
replay_shadow_helm_args() {
  local repository="$1" tag="$2"
  REPLAY_SHADOW_HELM_ARGS=()
  [ "${REPLAY_SHADOW_ACTIVE:-false}" = "true" ] || return 0
  # shellcheck disable=SC2034 # read by hack/ci-deploy.sh, which sources this file
  REPLAY_SHADOW_HELM_ARGS=(
    --set "litellm.replayShadow.enabled=true"
    --set-string "litellm.replayShadow.image.repository=${repository}"
    --set-string "litellm.replayShadow.image.tag=${tag}"
    --set-string "litellm.replayShadow.job.kind=${REPLAY_SHADOW_KIND}"
    --set-string "litellm.replayShadow.job.project=${REPLAY_SHADOW_PROJECT}"
    --set-string "litellm.replayShadow.job.build=${REPLAY_SHADOW_BUILD}"
    --set-string "litellm.replayShadow.job.pr=${REPLAY_SHADOW_PR}"
  )
  # Shadow sets nothing more, so a shadow install is what it was before the
  # modes existed. Replay is the only mode that serves, and the chart wants
  # both switches for it.
  case "${REPLAY_SHADOW_MODE:-${REPLAY_MODE_SHADOW}}" in
  "${REPLAY_MODE_RECORD}")
    REPLAY_SHADOW_HELM_ARGS+=(
      --set-string "litellm.replayShadow.mode=${REPLAY_MODE_RECORD}"
      --set-string "litellm.replayShadow.cacheDir=${REPLAY_CACHE_POD_DIR}"
    )
    ;;
  "${REPLAY_MODE_REPLAY}")
    # A presubmit replays only the cases it read from its base; the proxy
    # serves every request when the list is empty, so an empty one never
    # reaches the chart.
    if [ "${REPLAY_SHADOW_KIND}" = "${REPLAY_SHADOW_KIND_PRESUBMIT}" ] && [ -z "${REPLAY_PRESUBMIT_CASES:-}" ]; then
      echo "ERROR: a presubmit proxy in replay mode with no case list (resolve_replay_presubmit_cases); it would serve every request." >&2
      REPLAY_SHADOW_HELM_ARGS=()
      return 1
    fi
    REPLAY_SHADOW_HELM_ARGS+=(
      --set-string "litellm.replayShadow.mode=${REPLAY_MODE_REPLAY}"
      --set-string "litellm.replayShadow.cacheDir=${REPLAY_CACHE_POD_DIR}"
      --set "litellm.replayShadow.allowServe=true"
    )
    if [ "${REPLAY_SHADOW_KIND}" = "${REPLAY_SHADOW_KIND_PRESUBMIT}" ]; then
      # One indexed --set-string per case: each stays a string, and no comma
      # reaches Helm's own --set splitting.
      local case_id index=0
      local -a case_ids
      IFS=, read -r -a case_ids <<< "${REPLAY_PRESUBMIT_CASES}"
      for case_id in "${case_ids[@]}"; do
        REPLAY_SHADOW_HELM_ARGS+=(--set-string "${REPLAY_PRESUBMIT_SERVE_CASES_VALUE}[${index}]=${case_id}")
        index=$((index + 1))
      done
    fi
    ;;
  esac
}

# stage_replay_proxy_base <repo root>: under EVAL_REPLAY_PROXY_FROM_BASE=true,
# extracts the files the proxy image copies from PULL_BASE_SHA into
# <repo root>/REPLAY_PROXY_BASE_CONTEXT_DIR and sets
# REPLAY_SHADOW_CONTEXT_SUBSTITUTION to the Cloud Build substitution that
# builds from there. Empty otherwise, so the build is what it was. Without
# PULL_BASE_SHA (a periodic) it is an error rather than a no-op: the switch
# asks for a base the run does not have, and a job that sets it expecting a
# pinned proxy must not get the checkout's in silence. A base the checkout
# lacks (a shallow clone) is fetched from REPLAY_PROXY_BASE_REMOTE
# (_replay_base_commit_present); one that cannot be fetched is an error, never
# a fall-back to the checkout's tree.
stage_replay_proxy_base() {
  local repo="$1" sha out version
  REPLAY_SHADOW_CONTEXT_SUBSTITUTION=""
  case "${EVAL_REPLAY_PROXY_FROM_BASE:-${REPLAY_PROXY_FROM_BASE_DEFAULT}}" in
  false) return 0 ;;
  true) ;;
  *)
    echo "ERROR: EVAL_REPLAY_PROXY_FROM_BASE='${EVAL_REPLAY_PROXY_FROM_BASE}' must be true or false." >&2
    return 1
    ;;
  esac
  if [ "${REPLAY_SHADOW_ACTIVE:-false}" != "true" ]; then
    echo "Replay proxy from base: no proxy is built on this run; EVAL_REPLAY_PROXY_FROM_BASE=true has nothing to pin." >&2
    return 0
  fi
  sha="${PULL_BASE_SHA:-}"
  if ! [[ "${sha}" =~ ${REPLAY_COMMIT_RE} ]]; then
    echo "ERROR: EVAL_REPLAY_PROXY_FROM_BASE=true needs PULL_BASE_SHA, a full commit SHA; got '${sha}'. Unset the switch on a run with no base." >&2
    return 1
  fi
  _replay_base_commit_present "${repo}" "${sha}" || return 1
  out="${repo}/${REPLAY_PROXY_BASE_CONTEXT_DIR}"
  rm -rf "${out:?}"
  mkdir -p "${out}"
  if ! git -C "${repo}" archive "${sha}" "${REPLAY_PROXY_BASE_PATHS[@]}" | tar -x -C "${out}" \
    || [ ! -f "${out}/${REPLAY_PROXY_DOCKERFILE}" ]; then
    echo "ERROR: could not extract the replay proxy's files at PULL_BASE_SHA=${sha} into ${out}." >&2
    return 1
  fi
  # The version the base's normalizer keys with, read from its own constant.
  version="$(python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import normalizer; print(normalizer.NORMALIZER_VERSION)' \
    "${out}/hack/replay-proxy" 2>/dev/null)" || version="${REPLAY_PROXY_BASE_VERSION_UNREADABLE}"
  echo "Replay proxy from base: building from PULL_BASE_SHA=${sha} (hack/replay-proxy tree $(git -C "${repo}" rev-parse "${sha}:hack/replay-proxy"), NORMALIZER_VERSION ${version})"
  # shellcheck disable=SC2034 # read by hack/ci-deploy.sh, which sources this file
  REPLAY_SHADOW_CONTEXT_SUBSTITUTION=",_REPLAY_SHADOW_PROXY_CONTEXT=${REPLAY_PROXY_BASE_CONTEXT_DIR}"
}

# The chart value that turns on per-request eval run tags
# (deploy/docker/patches/eval_run_tag.py), into EVAL_RUN_TAGS_HELM_ARGS: on
# whenever the replay proxy is, since the proxy is what logs the tag and keeps
# the header from LiteLLM; EVAL_RUN_TAGS=false turns it off. Empty otherwise,
# so a run without the proxy installs exactly what it did before.
eval_run_tags_helm_args() {
  EVAL_RUN_TAGS_HELM_ARGS=()
  if [ "${REPLAY_SHADOW_ACTIVE:-false}" != "true" ] || [ "${EVAL_RUN_TAGS:-true}" = "false" ]; then
    return 0
  fi
  # shellcheck disable=SC2034 # read by hack/ci-deploy.sh, which sources this file
  EVAL_RUN_TAGS_HELM_ARGS=(--set "platformAgent.deployment.evalRunTags=true")
}

# ─── Inference-replay shadow mode: the collector (the eval's lifetime) ───────
# Starts collect_shadow.py in the background when resolve_replay_shadow says
# the proxy is on, pinned to AGENT_CLUSTER_CONTEXT; call once the context is
# known. A second call is a no-op. Disowned and writing to its own artifact,
# never the job's stdout, for the reasons start_agent_pod_watch gives. It
# stops by itself when this shell is gone (--parent-pid). Never fails the
# caller: a setting resolve_replay_shadow refuses, or a missing python3 or
# gcloud, is a warning and no collector.
#
# A scheduled run uploads under the kind hack/ci-deploy.sh stamped on the
# proxy, read back from its Deployment, rather than this shell's own account
# check: the deploy and the eval are two processes that each ask gcloud, and a
# collector filing under another folder than the lines' tag would have them
# dropped by the analysis. When the Deployment can't be read, this shell's own
# answer stands. A presubmit stays a presubmit whatever the Deployment says.
#
# The collector runs in the mode the deploy installed the proxy in, read back
# from its Deployment (_replay_shadow_deployed_mode): record when the proxy
# records, so its cache is always emptied, and shadow when it doesn't, so a
# shadow proxy is never recorded against, whatever this shell's own account
# check answers. Only when the Deployment can't be read does this shell's own
# resolution decide; the proxy then bounds its own cache (REPLAY_DATA_MAX_BYTES).
# Record and replay keep what they copy in a private directory on this machine
# (REPLAY_KEEP_DIR), never the artifacts.
#
# A recording collector passes the checkout's commit (--commit), which every
# publish record names; the lane's passes the commit it replays on and
# REPLAY_LANE_COMMIT_SOURCE (--lane-commit, --lane-commit-source), which its
# report names.
REPLAY_SHADOW_COLLECTOR_PID=""
REPLAY_SHADOW_COLLECTOR_WAIT_SECONDS=""
# The mode the started collector runs in, which require_replay_rerecord_recording reads.
REPLAY_SHADOW_COLLECTOR_MODE=""
REPLAY_KEEP_DIR=""
REPLAY_LANE_SEED_DIR=""
REPLAY_LANE_NIGHTLY_RUNS=""
REPLAY_LANE_NEWEST_NIGHT=""
# The commit this checkout is at, or nothing when git can't say or prints
# something other than a full SHA-1 (REPLAY_COMMIT_RE).
_replay_checkout_commit() {
  local commit=""
  if [ -n "${REPLAY_CHECKOUT_DIR:-}" ] && command -v git >/dev/null 2>&1; then
    commit="$(git -C "${REPLAY_CHECKOUT_DIR}" rev-parse --verify --quiet HEAD 2>/dev/null)" || commit=""
  fi
  if [ -n "${commit}" ] && ! [[ "${commit}" =~ ${REPLAY_COMMIT_RE} ]]; then
    echo "WARNING: git names this checkout's commit '${commit}', not a full SHA-1; the collector is told none." >&2
    commit=""
  fi
  echo "${commit}"
}

# The lane's REPLAY_LANE_COMMIT_SOURCE, or nothing when it is unset or neither
# REPLAY_LANE_COMMIT_SOURCE_RECORDING nor REPLAY_LANE_COMMIT_SOURCE_MAIN.
_replay_lane_commit_source() {
  case "${REPLAY_LANE_COMMIT_SOURCE:-}" in
  "${REPLAY_LANE_COMMIT_SOURCE_RECORDING}" | "${REPLAY_LANE_COMMIT_SOURCE_MAIN}")
    echo "${REPLAY_LANE_COMMIT_SOURCE}"
    ;;
  "") ;;
  *)
    echo "WARNING: REPLAY_LANE_COMMIT_SOURCE='${REPLAY_LANE_COMMIT_SOURCE}' is neither ${REPLAY_LANE_COMMIT_SOURCE_RECORDING} nor ${REPLAY_LANE_COMMIT_SOURCE_MAIN}; the lane's report leaves it unstated." >&2
    ;;
  esac
}

# _replay_prerecord_check <namespace> <artifact dir>: whether this night may
# record. A presubmit leased into the same pool project earlier held cluster
# admin there, and what it left that the chart doesn't own survives teardown;
# the replay key covers every tool result, so only leftovers on the answer path
# can poison a recorded answer (#9151). prerecord_check.py reads that path
# against the release's manifest and GKE's own objects. With
# EVAL_REPLAY_PRERECORD_ENFORCE=true, anything but a clean pass (a mismatch, a
# read it could not make, a timeout) means no recording: the collector runs in
# shadow and nothing is published. Otherwise (the default) the check only
# reports: its findings go to the log and the artifact and the night records,
# so a check that misreads a healthy night can't silently stop the cache. Never
# fails the run.
_replay_prerecord_check() {
  local namespace="$1" artifact_dir="$2" code=0 out bound=() scope=()
  # The re-record ran the IAM check before it claimed (replay_preclaim_check).
  [ "${EVAL_REPLAY_RERECORD:-false}" != "true" ] || scope=(--checks "${REPLAY_RERECORD_POSTDEPLOY_CHECKS}")
  # The answer-path check reads the release with helm, and the script that runs
  # this (hack/ci-eval-pr.sh) puts no helm on PATH: ci-deploy.sh's ensure_helm
  # ran in its own process. Without it, every report-only night read the check
  # as "No such file or directory: 'helm'". The same pinned helm and cache
  # directory; a failed fetch leaves the check to report that read as before.
  ensure_helm >&2 || true
  ! command -v timeout >/dev/null 2>&1 || bound=(timeout "${REPLAY_PRERECORD_TIMEOUT_SECONDS}")
  out="$(${bound[@]+"${bound[@]}"} python3 "${REPLAY_PRERECORD_CHECK_SCRIPT}" \
    --project "${PROJECT_ID:-}" --namespace "${namespace}" --context "${AGENT_CLUSTER_CONTEXT:-}" \
    --verifier "${REPLAY_PRERECORD_VERIFIER}" --report "${artifact_dir}/${REPLAY_PRERECORD_REPORT}" \
    ${scope[@]+"${scope[@]}"} \
    --deadline-seconds "$((REPLAY_PRERECORD_TIMEOUT_SECONDS - REPLAY_PRERECORD_REPORT_MARGIN_SECONDS))" 2>&1)" || code=$?
  # In the job log and in the collector's own log, where the night's replay
  # counts are read, so a report-only finding is seen.
  [ -z "${out}" ] || printf '%s\n' "${out}" | tee -a "${artifact_dir}/${REPLAY_SHADOW_COLLECTOR_LOG}" >&2
  if [ "${code}" -eq 0 ]; then
    echo "Replay proxy: the answer path matches main's declaration and GKE's own objects; this night records." >&2
    return 0
  fi
  if [ "${EVAL_REPLAY_PRERECORD_ENFORCE:-false}" != "true" ]; then
    echo "WARNING: replay proxy: the pre-record check did not pass (exit ${code}; ${REPLAY_PRERECORD_REPORT}); it only reports while EVAL_REPLAY_PRERECORD_ENFORCE is not true, so this night still records (#9151)." >&2
    return 0
  fi
  echo "WARNING: replay proxy: the pre-record check did not pass (exit ${code}; ${REPLAY_PRERECORD_REPORT}); this night records nothing into the shared replay cache, and the collector runs in shadow mode (#9151)." >&2
  return 1
}

# replay_preclaim_check <namespace> <artifact dir>: the re-record's checks
# before it claims (REPLAY_PRECLAIM_CHECKS), report-only: their findings and
# failed reads are written as advisory (a refused or transient read as a note)
# and never stop the tick. Returns non-zero
# only when the check could not run (an error, or a timeout: its own deadline or
# the outer one), so the job releases its lease without spending a claim.
replay_preclaim_check() {
  local namespace="$1" artifact_dir="$2" code=0 out bound=()
  ! command -v timeout >/dev/null 2>&1 || bound=(timeout "${REPLAY_PRERECORD_TIMEOUT_SECONDS}")
  out="$(${bound[@]+"${bound[@]}"} python3 "${REPLAY_PRERECORD_CHECK_SCRIPT}" \
    --project "${PROJECT_ID:-}" --namespace "${namespace}" --context "${AGENT_CLUSTER_CONTEXT:-}" \
    --verifier "${REPLAY_PRERECORD_VERIFIER}" --report "${artifact_dir}/${REPLAY_PRECLAIM_REPORT}" \
    --checks "${REPLAY_PRECLAIM_CHECKS}" --enforce none \
    --deadline-seconds "$((REPLAY_PRERECORD_TIMEOUT_SECONDS - REPLAY_PRERECORD_REPORT_MARGIN_SECONDS))" 2>&1)" || code=$?
  [ -z "${out}" ] || printf '%s\n' "${out}" >&2
  if [ "${code}" -ne 0 ]; then
    echo "ERROR: replay re-record: the pre-claim check could not run (exit ${code}; ${REPLAY_PRECLAIM_REPORT}); the project goes back without a claim." >&2
    return 1
  fi
  echo "Replay re-record: pre-claim check ran; its findings, if any, are advisory (${REPLAY_PRECLAIM_REPORT})." >&2
}

start_replay_shadow_collector() {
  [ -z "${REPLAY_SHADOW_COLLECTOR_PID}" ] || return 0
  if ! resolve_replay_shadow; then
    echo "WARNING: the shadow proxy's collector is not started (the setting above); this run's proxy lines stay in the cluster and are lost with it." >&2
    return 0
  fi
  # resolve_replay_shadow put a presubmit back in shadow mode; the base's case
  # list, as prepare_replay_presubmit_cache read it, decides. Its lines were
  # printed there, so only a failed re-read says anything here.
  if [ "${REPLAY_PRESUBMIT_ACTIVE}" = "true" ]; then
    local presubmit_repo
    presubmit_repo="$(git -C "${REPLAY_CHECKOUT_DIR:-}" rev-parse --show-toplevel 2>/dev/null)" || presubmit_repo=""
    if [ -z "${REPLAY_CHECKOUT_DIR:-}" ] || [ -z "${presubmit_repo}" ] \
      || ! resolve_replay_presubmit_cases "${presubmit_repo}" >/dev/null 2>&1; then
      echo "WARNING: replay in presubmits: could not re-read ${REPLAY_PRESUBMIT_CASES_FILE} at PULL_BASE_SHA; the collector starts from shadow mode." >&2
    fi
  fi
  [ "${REPLAY_SHADOW_ACTIVE}" = "true" ] || return 0
  local tool
  for tool in python3 gcloud kubectl; do
    if ! command -v "${tool}" >/dev/null 2>&1; then
      echo "WARNING: the shadow proxy's collector is not started: no ${tool} on PATH." >&2
      return 0
    fi
  done
  local namespace="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}"
  # A scheduled run's kind is what the deploy stamped; a presubmit stays a
  # presubmit and the replay lane the lane, whatever the Deployment says.
  if [ "${REPLAY_SHADOW_KIND}" = "${REPLAY_SHADOW_KIND_NIGHTLY}" ] || [ "${REPLAY_SHADOW_KIND}" = "${REPLAY_SHADOW_KIND_NIGHTLY_UNTRUSTED}" ]; then
    local deployed_kind
    deployed_kind="$(_replay_shadow_deployed_kind "${namespace}")"
    case "${deployed_kind}" in
    "${REPLAY_SHADOW_KIND_NIGHTLY}" | "${REPLAY_SHADOW_KIND_NIGHTLY_UNTRUSTED}")
      if [ "${deployed_kind}" != "${REPLAY_SHADOW_KIND}" ]; then
        echo "Shadow replay proxy: uploading as ${deployed_kind}, the kind the deploy stamped on the proxy, not ${REPLAY_SHADOW_KIND} from this shell's own check." >&2
      fi
      REPLAY_SHADOW_KIND="${deployed_kind}"
      ;;
    *)
      echo "WARNING: could not read the kind the deploy stamped on ${REPLAY_SHADOW_DEPLOYMENT} ('${deployed_kind}'); the collector uploads as ${REPLAY_SHADOW_KIND} from this shell's own check, and the analysis drops any line tagged otherwise." >&2
      ;;
    esac
  fi
  local artifact_dir="${ARTIFACTS:-/tmp/artifacts}"
  mkdir -p "${artifact_dir}" 2>/dev/null || true
  local mode="${REPLAY_SHADOW_MODE}" final_deadline="${REPLAY_SHADOW_COLLECTOR_FINAL_DEADLINE_SECONDS}" deployed
  # The deploy decided the mode; the collector follows the proxy, so a proxy
  # recording is always emptied and a shadow one is never recorded against,
  # whatever this shell's own check answers.
  if deployed="$(_replay_shadow_deployed_mode "${namespace}")"; then
    case "${deployed}" in
    "${REPLAY_MODE_RECORD}")
      # Only a nightly may publish: a presubmit or a replay lane facing a
      # recording proxy collects in shadow and never gets the cache bucket.
      if [ "${REPLAY_SHADOW_KIND}" = "${REPLAY_SHADOW_KIND_NIGHTLY}" ]; then
        if [ "${deployed}" != "${mode}" ]; then
          echo "Replay proxy: the collector runs in record mode, the mode the deploy installed, not ${mode} from this shell's own check." >&2
        fi
        mode="${deployed}"
      else
        echo "WARNING: ${REPLAY_SHADOW_DEPLOYMENT} records, but this is a ${REPLAY_SHADOW_KIND} run; the collector runs in shadow mode and publishes nothing." >&2
        mode="${REPLAY_MODE_SHADOW}"
      fi
      ;;
    "${REPLAY_MODE_SHADOW}" | "${REPLAY_MODE_REPLAY}")
      if [ "${deployed}" != "${mode}" ]; then
        echo "Replay proxy: the collector runs in ${deployed} mode, the mode the deploy installed, not ${mode} from this shell's own check." >&2
      fi
      mode="${deployed}"
      ;;
    *)
      echo "WARNING: ${REPLAY_SHADOW_DEPLOYMENT} reads ${REPLAY_SHADOW_PROXY_MODE_VAR}='${deployed}'; the collector runs in shadow mode." >&2
      mode="${REPLAY_MODE_SHADOW}"
      ;;
    esac
  else
    echo "Replay proxy: could not read the installed mode from ${REPLAY_SHADOW_DEPLOYMENT}; the collector runs in ${mode} mode from this shell's own check." >&2
  fi
  if [ "${mode}" = "${REPLAY_MODE_RECORD}" ] && [ -z "${REPLAY_CACHE_BUCKET:-}" ]; then
    if ! REPLAY_CACHE_BUCKET="$(_replay_cache_bucket)"; then
      mode="${REPLAY_MODE_SHADOW}"
    fi
  fi
  if [ "${mode}" = "${REPLAY_MODE_RECORD}" ] && ! _replay_prerecord_check "${namespace}" "${artifact_dir}"; then
    mode="${REPLAY_MODE_SHADOW}"
  fi
  # A presubmit's replay proxy is collected as the lane's is, in replay mode
  # with the directory prepare_replay_presubmit_cache filled (an empty one when
  # the fetch brought nothing). Without one (the base's scripts could not be
  # extracted) it is collected as shadow, which needs no seed.
  if [ "${mode}" = "${REPLAY_MODE_REPLAY}" ] && [ "${REPLAY_SHADOW_KIND}" = "${REPLAY_SHADOW_KIND_PRESUBMIT}" ] \
    && [ -z "${REPLAY_LANE_SEED_DIR:-}" ]; then
    echo "Replay in presubmits: no cache directory was prepared, so the collector runs in shadow mode and seeds no pod." >&2
    mode="${REPLAY_MODE_SHADOW}"
  fi
  local args=(
    --namespace "${namespace}"
    --selector "${REPLAY_SHADOW_POD_SELECTOR}"
    --container "${REPLAY_SHADOW_CONTAINER}"
    --bucket "${REPLAY_SHADOW_BUCKET}"
    --kind "${REPLAY_SHADOW_KIND}"
    --project "${REPLAY_SHADOW_PROJECT}"
    --build "${REPLAY_SHADOW_BUILD}"
    --pr "${REPLAY_SHADOW_PR}"
    --interval "${REPLAY_SHADOW_COLLECTOR_INTERVAL_SECONDS}"
    --parent-pid "$$"
  )
  REPLAY_SHADOW_COLLECTOR_WAIT_SECONDS="${REPLAY_SHADOW_COLLECTOR_STOP_WAIT_SECONDS}"
  if [ "${mode}" != "${REPLAY_MODE_SHADOW}" ]; then
    if [ -z "${REPLAY_KEEP_DIR:-}" ] && ! REPLAY_KEEP_DIR="$(mktemp -d)"; then
      echo "WARNING: no directory to keep the proxy's ${mode} output in; the collector runs in shadow mode." >&2
      mode="${REPLAY_MODE_SHADOW}"
    fi
  fi
  case "${mode}" in
  "${REPLAY_MODE_RECORD}")
    args+=(--mode "${mode}" --keep-dir "${REPLAY_KEEP_DIR}" --cache-subdir "${REPLAY_CACHE_SUBDIR}"
      --publish-bucket "${REPLAY_CACHE_BUCKET}" --verdicts-dir "${artifact_dir}"
      --publish-interval "${REPLAY_RECORD_PUBLISH_INTERVAL_SECONDS}"
      --job-name "${JOB_NAME:-}" --forge "${EVAL_FORGE:-}"
      --commit "$(_replay_checkout_commit)")
    ;;
  "${REPLAY_MODE_REPLAY}")
    # The lane and a presubmit's replay alike (prepare_replay_presubmit_cache
    # leaves the nightly runs and newest night unset).
    args+=(--mode "${mode}" --keep-dir "${REPLAY_KEEP_DIR}" --cache-subdir "${REPLAY_CACHE_SUBDIR}"
      --seed-dir "${REPLAY_LANE_SEED_DIR:-}" --verdicts-dir "${artifact_dir}"
      --nightly-runs "${REPLAY_LANE_NIGHTLY_RUNS:-}" --newest-night "${REPLAY_LANE_NEWEST_NIGHT:-}"
      --lane-commit "$(_replay_checkout_commit)" --lane-commit-source "$(_replay_lane_commit_source)")
    ;;
  esac
  if [ "${mode}" != "${REPLAY_MODE_SHADOW}" ]; then
    final_deadline="${REPLAY_MODE_FINAL_DEADLINE_SECONDS}"
    REPLAY_SHADOW_COLLECTOR_WAIT_SECONDS="${REPLAY_MODE_STOP_WAIT_SECONDS}"
  fi
  args+=(--final-deadline "${final_deadline}")
  if [ -n "${AGENT_CLUSTER_CONTEXT:-}" ]; then
    args+=(--context "${AGENT_CLUSTER_CONTEXT}")
  fi
  python3 "${REPLAY_SHADOW_COLLECTOR_SCRIPT}" "${args[@]}" \
    >> "${artifact_dir}/${REPLAY_SHADOW_COLLECTOR_LOG}" 2>&1 < /dev/null &
  REPLAY_SHADOW_COLLECTOR_PID="$!"
  REPLAY_SHADOW_COLLECTOR_MODE="${mode}"
  disown "${REPLAY_SHADOW_COLLECTOR_PID}" 2>/dev/null || true
  echo "Shadow proxy collector started (${REPLAY_SHADOW_KIND}, ${mode} mode, build ${REPLAY_SHADOW_BUILD}); its counts go to ${REPLAY_SHADOW_COLLECTOR_LOG}"
  return 0
}

# Under EVAL_REPLAY_RERECORD=true, that start_replay_shadow_collector started a
# collector in record mode: a re-record whose collector runs in shadow (the
# pre-record check enforced, a proxy installed in another mode, a missing tool)
# publishes nothing, so the run stops before its cases rather than spend them.
# A no-op otherwise. Returns 1, with the reason.
require_replay_rerecord_recording() {
  [ "${EVAL_REPLAY_RERECORD:-${REPLAY_RERECORD_DEFAULT}}" = "true" ] || return 0
  if [ -z "${REPLAY_SHADOW_COLLECTOR_PID}" ] || [ "${REPLAY_SHADOW_COLLECTOR_MODE}" != "${REPLAY_MODE_RECORD}" ]; then
    echo "ERROR: EVAL_REPLAY_RERECORD=true, but no collector runs in ${REPLAY_MODE_RECORD} mode (started: '${REPLAY_SHADOW_COLLECTOR_PID:+yes}', mode '${REPLAY_SHADOW_COLLECTOR_MODE}'; the lines above say why), so nothing would be published; stopping before any case." >&2
    return 1
  fi
  return 0
}

# ─── The replay lane: the cache, fetched before any case ─────────────────────
# A no-op unless EVAL_REPLAY_LANE=true. Downloads what recent
# trusted nightlies selected from the shared cache (fetch_cache.py, into
# REPLAY_LANE_SEED_DIR, with their runs in REPLAY_LANE_NIGHTLY_RUNS and the
# newest night's builds in REPLAY_LANE_NEWEST_NIGHT) and seeds
# no pod: seed_replay_lane_cache does that, after the lane's live arm.
# Returns 1, with the reason, when there is nothing to replay: the lane would
# measure nothing, so the caller stops before its cases. Call once
# AGENT_CLUSTER_CONTEXT is set.
prepare_replay_lane_cache() {
  # Every other run is the collector's to resolve, which only warns.
  [ "${EVAL_REPLAY_LANE:-false}" = "true" ] || return 0
  resolve_replay_shadow || return 1
  [ "${REPLAY_SHADOW_MODE}" = "${REPLAY_MODE_REPLAY}" ] || return 0
  local namespace="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}" deployed work
  deployed="$(_replay_shadow_deployed_mode "${namespace}")" || deployed="${REPLAY_SHADOW_MODE_UNREADABLE}"
  if [ "${deployed}" != "${REPLAY_MODE_REPLAY}" ]; then
    echo "ERROR: the replay lane needs the proxy installed in replay mode; ${REPLAY_SHADOW_DEPLOYMENT} reads '${deployed}'." >&2
    return 1
  fi
  work="$(mktemp -d)" || return 1
  REPLAY_KEEP_DIR="${work}/keep"
  REPLAY_LANE_SEED_DIR="${work}/cache"
  REPLAY_LANE_NIGHTLY_RUNS="${work}/nightly-runs.json"
  REPLAY_LANE_NEWEST_NIGHT="${work}/${REPLAY_LANE_NEWEST_NIGHT_FILE}"
  mkdir -p "${REPLAY_KEEP_DIR}" "${REPLAY_LANE_SEED_DIR}" || return 1
  if ! python3 "${REPLAY_CACHE_FETCH_SCRIPT}" --bucket "${REPLAY_CACHE_BUCKET}" --dest "${REPLAY_LANE_SEED_DIR}" \
    --runs-out "${REPLAY_LANE_NIGHTLY_RUNS}" --night-out "${REPLAY_LANE_NEWEST_NIGHT}" --max-age-hours "${REPLAY_LANE_CACHE_MAX_AGE_HOURS}" \
    --max-bytes "${REPLAY_LANE_CACHE_MAX_BYTES}" --max-message-bytes "${REPLAY_LANE_MESSAGE_MAX_BYTES}" \
    --forge "${EVAL_FORGE:-}" \
    < /dev/null; then
    echo "ERROR: the replay lane found nothing to replay in gs://${REPLAY_CACHE_BUCKET} from the last ${REPLAY_LANE_CACHE_MAX_AGE_HOURS}h of nightlies at this checkout's normalizer version, refused what it found, or could not list it (the summary line above says which, by its error class)." >&2
    return 1
  fi
  echo "Replay lane: the cache is fetched; no proxy pod holds it until seed_replay_lane_cache."
  _replay_lane_check_ancestor_anchor
  return 0
}

# Report-only: whether fetch_cache.py --print-commit --ancestor-of HEAD, the
# anchor a run whose checkout is older than the newest night will use, picks
# the commit this job checked out. That holds only when the job is on a
# recording commit (REPLAY_LANE_COMMIT_SOURCE=recording), the checkout being its
# own ancestor; on main it only says so. A disagreement or a failed call only
# warns: it never changes the checkout, the fetch or the verdict.
_replay_lane_check_ancestor_anchor() {
  local checkout ancestor
  if [ "${REPLAY_LANE_COMMIT_SOURCE:-}" != "${REPLAY_LANE_COMMIT_SOURCE_RECORDING}" ]; then
    echo "Replay lane: the ancestor anchor check does not apply: REPLAY_LANE_COMMIT_SOURCE is '${REPLAY_LANE_COMMIT_SOURCE:-}', not ${REPLAY_LANE_COMMIT_SOURCE_RECORDING}, so the checkout is no recording night's commit."
    return 0
  fi
  checkout="$(_replay_checkout_commit)"
  ancestor="$(python3 "${REPLAY_CACHE_FETCH_SCRIPT}" --bucket "${REPLAY_CACHE_BUCKET}" --print-commit \
    --max-age-hours "${REPLAY_LANE_CACHE_MAX_AGE_HOURS}" --forge "${EVAL_FORGE:-}" \
    --ancestor-of "${REPLAY_LANE_ANCESTOR_REF}" --repo "${REPLAY_CHECKOUT_DIR:-${PWD}}" < /dev/null)" || ancestor=""
  if [ -n "${checkout}" ] && [ "${checkout}" = "${ancestor}" ]; then
    echo "Replay lane: the ancestor anchor (--ancestor-of ${REPLAY_LANE_ANCESTOR_REF}) agrees with the checkout: ${checkout}."
  else
    echo "WARNING: the ancestor anchor (--ancestor-of ${REPLAY_LANE_ANCESTOR_REF}) printed '${ancestor}' where the checkout is '${checkout}'; report-only, the lane goes on unchanged." >&2
  fi
  return 0
}

# _replay_seed_once <collect_shadow.py> <keep dir> <seed dir> [collect_shadow.py flag...]:
# one collect_shadow.py --seed-once pass over every live proxy pod, in replay
# mode, with any further flags appended (the lane passes its retries; a
# presubmit passes none). Returns its status; the caller decides whether a
# failure fails the run (the lane) or only warns (a presubmit).
_replay_seed_once() {
  local script="$1" keep_dir="$2" seed_dir="$3"
  shift 3
  local namespace="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}"
  local args=(
    --namespace "${namespace}" --selector "${REPLAY_SHADOW_POD_SELECTOR}" --container "${REPLAY_SHADOW_CONTAINER}"
    --bucket "${REPLAY_SHADOW_BUCKET}" --kind "${REPLAY_SHADOW_KIND}" --build "${REPLAY_SHADOW_BUILD}"
    --mode "${REPLAY_MODE_REPLAY}" --keep-dir "${keep_dir}" --cache-subdir "${REPLAY_CACHE_SUBDIR}"
    --seed-dir "${seed_dir}" --seed-once
  )
  if [ -n "${AGENT_CLUSTER_CONTEXT:-}" ]; then
    args+=(--context "${AGENT_CLUSTER_CONTEXT}")
  fi
  python3 "${script}" "${args[@]}" "$@" < /dev/null
}

# Seeds every live proxy pod with what prepare_replay_lane_cache fetched
# (collect_shadow.py --seed-once; a pod draining after a rollout is skipped);
# the collector then seeds any pod that replaces one. Until this runs, a
# replay proxy's cache is empty, so every request misses and goes to the model:
# the lane's live arm runs before it. A no-op when nothing was fetched (off the
# lane, or a lane proxy not in replay mode). Returns 1, with the reason, when no
# live pod ran or one did not take the cache. Call before
# start_replay_shadow_collector.
seed_replay_lane_cache() {
  [ "${EVAL_REPLAY_LANE:-false}" = "true" ] || return 0
  [ -n "${REPLAY_LANE_SEED_DIR:-}" ] || return 0
  if ! _replay_seed_once "${REPLAY_SHADOW_COLLECTOR_SCRIPT}" "${REPLAY_KEEP_DIR}" "${REPLAY_LANE_SEED_DIR}" \
    --seed-retries "${REPLAY_LANE_SEED_RETRIES}"; then
    echo "ERROR: no live replay proxy pod was running, or one did not take the cache (the lines above count them)." >&2
    return 1
  fi
  echo "Replay lane: the cache is in every live proxy pod; the collector seeds any pod that replaces one."
  return 0
}

# ─── Replay in presubmits: the cache, fetched and seeded before any case ─────
# A no-op unless EVAL_REPLAY_PRESUBMIT=true. Reads the case list from
# PULL_BASE_SHA (resolve_replay_presubmit_cases); with a non-empty list and the
# proxy installed in replay mode, takes the base's hack/replay-proxy and its
# fetch_cache.py's download, at the base's normalizer version and under the
# lane's trust, window and disk rules, kept to builds that graded a listed case
# (--cases) and with REPLAY_PRESUBMIT_FETCH_FLAGS (no stored messages), then
# runs its collect_shadow.py --seed-once. The deploy normally started that
# download in the background (start_replay_presubmit_fetch), and this waits for
# it, at most REPLAY_PRESUBMIT_FETCH_WAIT_SECONDS, and prints its log; with none
# started (a deploy that could not stage it, a run outside the deploy script),
# one _replay_presubmit_fetch_adopt refuses, one started for another base or
# case list, or one stopped before it finished, it runs the download here, as
# before. The seed and the collector always run from this shell's own extract
# of the base; the background directory is read only for its cache. It sets REPLAY_KEEP_DIR,
# REPLAY_LANE_SEED_DIR and REPLAY_SHADOW_COLLECTOR_SCRIPT (the base's copy), so
# start_replay_shadow_collector starts the collector as the lane's: replay
# mode, with the verdicts directory, seeding any pod that replaces one or did
# not take the cache. Nothing is written to the cache bucket.
#
# Never fails the run, unlike the lane. A list it cannot read, a proxy not in
# replay mode, or a fetch that brings no answer, cannot list the records (the
# Prow runner needs read access to the cache bucket), is still running after the
# wait, or was stopped is a warning naming the reason, and the run goes on with
# an empty seed directory: every request goes live. A seed a pod did not take
# only warns: a pod that took it serves the listed cases, and the collector
# seeds the others at their turn. Call once AGENT_CLUSTER_CONTEXT is set, before
# start_replay_shadow_collector.
_replay_presubmit_live() {
  echo "WARNING: replay in presubmits: $1; the run goes on with no cache seeded, so every request goes live." >&2
}

# _replay_presubmit_fetch_flags <fetch_cache.py>: prints, one per line, each of
# REPLAY_PRESUBMIT_FETCH_FLAGS the script's --help names, and says on stderr
# which it does not, so a base older than a flag still fetches as before.
_replay_presubmit_fetch_flags() {
  local script="$1" usage flag
  usage="$(python3 "${script}" --help 2>/dev/null < /dev/null)" || usage=""
  for flag in "${REPLAY_PRESUBMIT_FETCH_FLAGS[@]}"; do
    if grep -qF -- "${flag}" <<<"${usage}"; then
      printf '%s\n' "${flag}"
    else
      echo "Replay in presubmits: PULL_BASE_SHA's fetch_cache.py takes no ${flag}; the fetch runs without it." >&2
    fi
  done
}

# _replay_presubmit_extract_base <repo> <work>: PULL_BASE_SHA's
# REPLAY_PRESUBMIT_BASE_SCRIPTS_DIR under <work>/base, never the pull
# request's, beside empty <work>/keep and <work>/cache. Returns 1 when the
# extract fails or leaves out either script.
_replay_presubmit_extract_base() {
  local repo="$1" work="$2"
  local scripts="${work}/base/${REPLAY_PRESUBMIT_BASE_SCRIPTS_DIR}"
  mkdir -p "${work}/base" "${work}/keep" "${work}/cache" || return 1
  git -C "${repo}" archive "${PULL_BASE_SHA}" "${REPLAY_PRESUBMIT_BASE_SCRIPTS_DIR}" | tar -x -C "${work}/base" || return 1
  [ -f "${scripts}/fetch_cache.py" ] && [ -f "${scripts}/collect_shadow.py" ]
}

# _replay_presubmit_fetch_argv <work>: sets REPLAY_PRESUBMIT_FETCH_ARGV to the
# extracted base's fetch_cache.py and its arguments, filling <work>/cache; the
# background and the foreground fetch run the same command.
_replay_presubmit_fetch_argv() {
  local work="$1" flag
  local script="${work}/base/${REPLAY_PRESUBMIT_BASE_SCRIPTS_DIR}/fetch_cache.py"
  REPLAY_PRESUBMIT_FETCH_ARGV=("${script}" --bucket "${REPLAY_CACHE_BUCKET}" --dest "${work}/cache"
    --max-age-hours "${REPLAY_LANE_CACHE_MAX_AGE_HOURS}"
    --max-bytes "${REPLAY_LANE_CACHE_MAX_BYTES}" --max-message-bytes "${REPLAY_LANE_MESSAGE_MAX_BYTES}"
    --forge "${EVAL_FORGE:-}" --cases "${REPLAY_PRESUBMIT_CASES}")
  while IFS= read -r flag; do
    REPLAY_PRESUBMIT_FETCH_ARGV+=("${flag}")
  done < <(_replay_presubmit_fetch_flags "${script}")
}

# TMPDIR without a trailing slash, where the background fetch's directory and handoff file go.
_replay_presubmit_fetch_tmp() {
  local tmp="${TMPDIR:-/tmp}"
  while [ "${#tmp}" -gt 1 ] && [ "${tmp%/}" != "${tmp}" ]; do
    tmp="${tmp%/}"
  done
  printf '%s\n' "${tmp}"
}

# The handoff file for this run, named for BUILD_ID (the deploy and the eval
# see the same one); returns 1 when BUILD_ID is not one REPLAY_SHADOW_BUILD_RE takes.
_replay_presubmit_fetch_handoff() {
  [[ "${BUILD_ID:-}" =~ ${REPLAY_SHADOW_BUILD_RE} ]] || return 1
  printf '%s/%s%s%s\n' "$(_replay_presubmit_fetch_tmp)" "${REPLAY_PRESUBMIT_FETCH_DIR_PREFIX}" "${BUILD_ID}" \
    "${REPLAY_PRESUBMIT_FETCH_HANDOFF_SUFFIX}"
}

# _replay_presubmit_private <path> <mode> [<other mode>]: whether <path>
# exists, is no symlink, is this user's, and has exactly <mode> (or <other mode>).
_replay_presubmit_private() {
  local path="$1" mode="$2" other="${3:-$2}"
  [ -e "${path}" ] && [ ! -L "${path}" ] && [ -O "${path}" ] \
    && [ -n "$(find "${path}" -maxdepth 0 \( -perm "${mode}" -o -perm "${other}" \) 2>/dev/null)" ]
}

# _replay_presubmit_pid_alive <pid>: whether the process runs. A zombie (dead,
# not yet reaped) is not, though `kill -0` would say it is: its state is read
# from REPLAY_PRESUBMIT_PROC_DIR where the host has one (the Prow image), and
# from ps elsewhere; with neither, `kill -0` decides.
_replay_presubmit_pid_alive() {
  local pid="$1" key value state=""
  [[ "${pid}" =~ ${REPLAY_PRESUBMIT_PID_RE} ]] || return 1
  if [ -d "${REPLAY_PRESUBMIT_PROC_DIR}/self" ] || [ -d "${REPLAY_PRESUBMIT_PROC_DIR}/1" ]; then
    [ -r "${REPLAY_PRESUBMIT_PROC_DIR}/${pid}/status" ] || return 1
    while read -r key value _; do
      [ "${key}" != "State:" ] || state="${value}"
    done < "${REPLAY_PRESUBMIT_PROC_DIR}/${pid}/status"
  elif command -v ps >/dev/null 2>&1; then
    state="$(ps -o stat= -p "${pid}" 2>/dev/null)" || state=""
    state="${state//[[:space:]]/}"
  else
    kill -0 "${pid}" 2>/dev/null
    return
  fi
  [ -n "${state}" ] && [ "${state:0:1}" != "Z" ]
}

# _replay_presubmit_fetch_adopt: sets REPLAY_PRESUBMIT_FETCH_DIR to the
# background fetch's directory when this run's deploy made it: the handoff file
# is this user's, mode 600 and no symlink; the directory it names is a mktemp
# name under TMPDIR, this user's, mode 700 and no symlink; and the nonce inside
# it is the handoff's. Otherwise returns 1, with REPLAY_PRESUBMIT_FETCH_REFUSAL
# saying why (empty when there is no handoff at all).
_replay_presubmit_fetch_adopt() {
  local handoff tmp dir="" nonce="" inside=""
  REPLAY_PRESUBMIT_FETCH_DIR=""
  REPLAY_PRESUBMIT_FETCH_REFUSAL=""
  handoff="$(_replay_presubmit_fetch_handoff)" || return 1
  [ -e "${handoff}" ] || [ -L "${handoff}" ] || return 1
  if [ ! -f "${handoff}" ] || ! _replay_presubmit_private "${handoff}" "${REPLAY_PRESUBMIT_FETCH_HANDOFF_MODE}"; then
    REPLAY_PRESUBMIT_FETCH_REFUSAL="its handoff file is not a private file of this user's"
    return 1
  fi
  { IFS= read -r dir && IFS= read -r nonce; } < "${handoff}" || true
  tmp="$(_replay_presubmit_fetch_tmp)"
  if [[ "${dir}" != "${tmp}/${REPLAY_PRESUBMIT_FETCH_DIR_PREFIX}"* ]] \
    || ! [[ "${dir#"${tmp}/${REPLAY_PRESUBMIT_FETCH_DIR_PREFIX}"}" =~ ${REPLAY_PRESUBMIT_FETCH_DIR_SUFFIX_RE} ]]; then
    REPLAY_PRESUBMIT_FETCH_REFUSAL="its handoff names no directory the deploy would make"
    return 1
  fi
  if [ ! -d "${dir}" ] \
    || ! _replay_presubmit_private "${dir}" "${REPLAY_PRESUBMIT_FETCH_DIR_MODE}" "${REPLAY_PRESUBMIT_FETCH_DIR_SETGID_MODE}"; then
    REPLAY_PRESUBMIT_FETCH_REFUSAL="its directory is not a private directory of this user's"
    return 1
  fi
  if [ -f "${dir}/${REPLAY_PRESUBMIT_FETCH_NONCE_FILE}" ] && [ ! -L "${dir}/${REPLAY_PRESUBMIT_FETCH_NONCE_FILE}" ]; then
    IFS= read -r inside < "${dir}/${REPLAY_PRESUBMIT_FETCH_NONCE_FILE}" || true
  fi
  if ! [[ "${nonce}" =~ ${REPLAY_PRESUBMIT_FETCH_NONCE_RE} ]] || [ "${inside}" != "${nonce}" ]; then
    REPLAY_PRESUBMIT_FETCH_REFUSAL="its directory's nonce is not the handoff's"
    return 1
  fi
  REPLAY_PRESUBMIT_FETCH_DIR="${dir}"
  return 0
}

# _replay_presubmit_fetch_worker <dir> <watch pid> <bound seconds> <fetch argv...>:
# runs in the background. The fetch gets its own process group, so a stop ends
# its gcloud copies too, and writes only to REPLAY_PRESUBMIT_FETCH_LOG. The
# worker stops it when TERM arrives (stop_replay_presubmit_fetch), when the
# watched process (the Prow job's shell) has ended (_replay_presubmit_pid_alive,
# which counts a zombie as ended), or past the bound, and leaves its verdict in
# REPLAY_PRESUBMIT_FETCH_STATUS_FILE either way: the fetch's exit status, or the
# word for why it stopped it.
_replay_presubmit_fetch_worker() {
  local dir="$1" watch="$2" limit="$3"
  shift 3
  local child="" nap="" verdict="" waited=0
  trap - EXIT
  # Before the fetch starts, so a stop at any point after this ends it (a TERM
  # before here ends the worker, with no fetch to leave behind).
  trap 'verdict="${REPLAY_PRESUBMIT_FETCH_STOPPED}"' TERM
  set +e
  if [ -z "${verdict}" ]; then
    set -m
    python3 "$@" > "${dir}/${REPLAY_PRESUBMIT_FETCH_LOG}" 2>&1 < /dev/null &
    child=$!
    set +m
    printf '%s\n' "${child}" > "${dir}/${REPLAY_PRESUBMIT_FETCH_CHILD_FILE}"
  fi
  while [ -z "${verdict}" ] && kill -0 "${child}" 2>/dev/null; do
    if ! _replay_presubmit_pid_alive "${watch}"; then
      verdict="${REPLAY_PRESUBMIT_FETCH_ORPHANED}"
    elif (( waited >= limit )); then
      verdict="${REPLAY_PRESUBMIT_FETCH_TIMED_OUT}"
    else
      # Backgrounded and waited on, so TERM is taken at once, not after the pause.
      sleep "${REPLAY_PRESUBMIT_FETCH_POLL_SECONDS}" &
      nap=$!
      wait "${nap}"
      nap=""
      waited=$((waited + REPLAY_PRESUBMIT_FETCH_POLL_SECONDS))
    fi
  done
  [ -z "${nap}" ] || kill "${nap}" 2>/dev/null
  if [ -n "${verdict}" ]; then
    [ -z "${child}" ] || kill -TERM -- "-${child}" 2>/dev/null || kill -TERM "${child}" 2>/dev/null
  else
    wait "${child}"
    verdict=$?
  fi
  printf '%s\n' "${verdict}" > "${dir}/${REPLAY_PRESUBMIT_FETCH_STATUS_FILE}.tmp" \
    && mv -f "${dir}/${REPLAY_PRESUBMIT_FETCH_STATUS_FILE}.tmp" "${dir}/${REPLAY_PRESUBMIT_FETCH_STATUS_FILE}"
}

# start_replay_presubmit_fetch <repo> <watch pid>: the deploy's half. Under
# REPLAY_PRESUBMIT_ACTIVE with a non-empty REPLAY_PRESUBMIT_CASES (after
# resolve_replay_presubmit_cases), makes the fetch's private directory and its
# handoff (above), extracts PULL_BASE_SHA's scripts into it and starts their
# fetch in the background, needing nothing of the cluster; the worker watches
# <watch pid> (the job's shell, named in the line it prints) and stops the
# fetch when it has ended. Prints one line; the fetch's own output waits in its
# log for the eval. Never fails the deploy: whatever it cannot do it says, and
# the eval then fetches before its first case.
start_replay_presubmit_fetch() {
  [ "${REPLAY_PRESUBMIT_ACTIVE:-false}" = "true" ] && [ -n "${REPLAY_PRESUBMIT_CASES:-}" ] || return 0
  local repo="$1" watch="$2" handoff dir nonce watched worker
  if ! handoff="$(_replay_presubmit_fetch_handoff)"; then
    echo "Replay in presubmits: BUILD_ID names no handoff for a background fetch; the eval fetches before its first case." >&2
    return 0
  fi
  nonce="$(od -An -tx1 -N "${REPLAY_PRESUBMIT_FETCH_NONCE_BYTES}" /dev/urandom 2>/dev/null | tr -d ' \n')" || nonce=""
  if ! rm -f "${handoff}" 2>/dev/null || ! [[ "${nonce}" =~ ${REPLAY_PRESUBMIT_FETCH_NONCE_RE} ]] \
    || ! dir="$(mktemp -d "$(_replay_presubmit_fetch_tmp)/${REPLAY_PRESUBMIT_FETCH_DIR_PREFIX}${REPLAY_PRESUBMIT_FETCH_DIR_TEMPLATE_SUFFIX}")"; then
    echo "WARNING: replay in presubmits: no private directory or nonce for a background fetch; the eval fetches before its first case." >&2
    return 0
  fi
  if ! chmod "${REPLAY_PRESUBMIT_FETCH_DIR_CHMOD}" "${dir}" || ! _replay_presubmit_extract_base "${repo}" "${dir}"; then
    echo "WARNING: replay in presubmits: could not stage ${REPLAY_PRESUBMIT_BASE_SCRIPTS_DIR} at PULL_BASE_SHA=${PULL_BASE_SHA} for a background fetch; the eval fetches before its first case." >&2
    rm -rf "${dir}"
    return 0
  fi
  # Every write is checked: under the deploy's errexit an unchecked one that
  # failed (a full TMPDIR) would end the deploy.
  if ! { printf '%s\n' "${nonce}" > "${dir}/${REPLAY_PRESUBMIT_FETCH_NONCE_FILE}" \
    && printf '%s\n' "${PULL_BASE_SHA}" > "${dir}/${REPLAY_PRESUBMIT_FETCH_BASE_FILE}" \
    && printf '%s\n' "${REPLAY_PRESUBMIT_CASES}" > "${dir}/${REPLAY_PRESUBMIT_FETCH_CASES_FILE}"; } 2>/dev/null; then
    _replay_presubmit_fetch_abandon "${dir}" "" "could not write the background fetch's files"
    return 0
  fi
  # noclobber: a handoff that appeared since the rm above is not ours to replace.
  if ! (umask "${REPLAY_PRESUBMIT_FETCH_UMASK}" && set -C && printf '%s\n%s\n' "${dir}" "${nonce}" > "${handoff}") 2>/dev/null; then
    _replay_presubmit_fetch_abandon "${dir}" "${handoff}" "could not write the background fetch's handoff"
    return 0
  fi
  _replay_presubmit_fetch_argv "${dir}"
  _replay_presubmit_fetch_worker "${dir}" "${watch}" "${REPLAY_PRESUBMIT_FETCH_MAX_SECONDS}" \
    "${REPLAY_PRESUBMIT_FETCH_ARGV[@]}" > /dev/null 2>&1 < /dev/null &
  worker=$!
  disown "${worker}" 2>/dev/null || true
  if ! printf '%s\n' "${worker}" 2>/dev/null > "${dir}/${REPLAY_PRESUBMIT_FETCH_PID_FILE}"; then
    # No stop could find it: end it here, while its pid is known.
    _replay_presubmit_fetch_end "${dir}" "${worker}"
    _replay_presubmit_fetch_abandon "${dir}" "${handoff}" "could not record the background fetch's worker, so it is stopped"
    return 0
  fi
  watched="$(ps -o comm= -p "${watch}" 2>/dev/null)" || watched=""
  echo "Replay in presubmits: fetching from gs://${REPLAY_CACHE_BUCKET} in the background, with PULL_BASE_SHA's fetch_cache.py, while the deploy runs, for ${REPLAY_PRESUBMIT_CASES}; it stops if pid ${watch} (${watched:-unknown}) ends first; the eval waits up to ${REPLAY_PRESUBMIT_FETCH_WAIT_SECONDS}s for it before its first case and prints its log (${REPLAY_PRESUBMIT_FETCH_LOG})."
  return 0
}

# _replay_presubmit_fetch_abandon <dir> <handoff or empty> <reason>: the
# deploy's way out of a background fetch it could not set up: warns, and
# removes the directory and the handoff, so the eval fetches in the foreground.
_replay_presubmit_fetch_abandon() {
  echo "WARNING: replay in presubmits: $3; the eval fetches before its first case." >&2
  rm -rf "$1"
  [ -z "$2" ] || rm -f "$2"
}

# stop_replay_presubmit_fetch: ends a background fetch that has not finished:
# TERM to the worker, which stops the fetch's process group and writes its
# verdict; past REPLAY_PRESUBMIT_FETCH_STOP_WAIT_SECONDS, KILL to both. A no-op
# with none started, one already done, or a directory _replay_presubmit_fetch_adopt
# refuses (its pids are not trusted). Never fails.
stop_replay_presubmit_fetch() {
  local dir pid
  _replay_presubmit_fetch_adopt || return 0
  dir="${REPLAY_PRESUBMIT_FETCH_DIR}"
  [ -f "${dir}/${REPLAY_PRESUBMIT_FETCH_PID_FILE}" ] && [ ! -f "${dir}/${REPLAY_PRESUBMIT_FETCH_STATUS_FILE}" ] || return 0
  pid="$(cat "${dir}/${REPLAY_PRESUBMIT_FETCH_PID_FILE}" 2>/dev/null)" || pid=""
  [[ "${pid}" =~ ${REPLAY_PRESUBMIT_PID_RE} ]] || return 0
  _replay_presubmit_fetch_end "${dir}" "${pid}"
  return 0
}

# _replay_presubmit_fetch_end <dir> <worker pid>: TERM to the worker, which
# stops the fetch's process group and writes its verdict; past
# REPLAY_PRESUBMIT_FETCH_STOP_WAIT_SECONDS without one, KILL to the fetch's
# group (when its pid was written) and the worker. Never fails.
_replay_presubmit_fetch_end() {
  local dir="$1" pid="$2" child waited=0
  kill -TERM "${pid}" 2>/dev/null || true
  while [ ! -f "${dir}/${REPLAY_PRESUBMIT_FETCH_STATUS_FILE}" ] && _replay_presubmit_pid_alive "${pid}" \
    && (( waited < REPLAY_PRESUBMIT_FETCH_STOP_WAIT_SECONDS )); do
    sleep "${REPLAY_PRESUBMIT_FETCH_STOP_POLL_SECONDS}"
    waited=$((waited + REPLAY_PRESUBMIT_FETCH_STOP_POLL_SECONDS))
  done
  if [ ! -f "${dir}/${REPLAY_PRESUBMIT_FETCH_STATUS_FILE}" ]; then
    child="$(cat "${dir}/${REPLAY_PRESUBMIT_FETCH_CHILD_FILE}" 2>/dev/null)" || child=""
    if [[ "${child}" =~ ${REPLAY_PRESUBMIT_PID_RE} ]]; then
      kill -KILL -- "-${child}" 2>/dev/null || kill -KILL "${child}" 2>/dev/null || true
    fi
    kill -KILL "${pid}" 2>/dev/null || true
  fi
  return 0
}

# Whether the background fetch in <dir> was started for this run's base and case list.
_replay_presubmit_fetch_matches() {
  local dir="$1"
  [ "$(cat "${dir}/${REPLAY_PRESUBMIT_FETCH_BASE_FILE}" 2>/dev/null)" = "${PULL_BASE_SHA:-}" ] \
    && [ "$(cat "${dir}/${REPLAY_PRESUBMIT_FETCH_CASES_FILE}" 2>/dev/null)" = "${REPLAY_PRESUBMIT_CASES:-}" ]
}

# _replay_presubmit_await_fetch <dir>: waits up to
# REPLAY_PRESUBMIT_FETCH_WAIT_SECONDS for the background fetch's verdict, prints
# how long it waited and the tail of the fetch's log, and returns 0 when the
# fetch exited 0. A fetch stopped before it could finish (its watched shell
# ended, or something stopped it) returns REPLAY_PRESUBMIT_AWAIT_REFETCH, so the
# caller fetches here. Anything else (still running after the wait, which this
# stops; past its bound; a failed fetch) warns with the reason
# (_replay_presubmit_live) and returns REPLAY_PRESUBMIT_AWAIT_LIVE.
_replay_presubmit_await_fetch() {
  local dir="$1" verdict="" waited=0 pid
  local status_file="${dir}/${REPLAY_PRESUBMIT_FETCH_STATUS_FILE}"
  pid="$(cat "${dir}/${REPLAY_PRESUBMIT_FETCH_PID_FILE}" 2>/dev/null)" || pid=""
  while [ ! -f "${status_file}" ] && (( waited < REPLAY_PRESUBMIT_FETCH_WAIT_SECONDS )); do
    # A worker gone without a verdict (killed) has nothing more to give.
    _replay_presubmit_pid_alive "${pid}" || break
    sleep "${REPLAY_PRESUBMIT_FETCH_POLL_SECONDS}"
    waited=$((waited + REPLAY_PRESUBMIT_FETCH_POLL_SECONDS))
  done
  [ ! -f "${status_file}" ] || verdict="$(cat "${status_file}" 2>/dev/null)"
  echo "Replay in presubmits: the background fetch's log (${REPLAY_PRESUBMIT_FETCH_LOG}), after waiting ${waited}s for it:"
  tail -n "${REPLAY_PRESUBMIT_FETCH_LOG_TAIL_LINES}" "${dir}/${REPLAY_PRESUBMIT_FETCH_LOG}" 2>/dev/null || true
  case "${verdict}" in
  0)
    return 0
    ;;
  "${REPLAY_PRESUBMIT_FETCH_ORPHANED}" | "${REPLAY_PRESUBMIT_FETCH_STOPPED}")
    echo "Replay in presubmits: the background fetch was stopped (${verdict}) before it finished; the fetch runs here instead." >&2
    return "${REPLAY_PRESUBMIT_AWAIT_REFETCH}"
    ;;
  "")
    stop_replay_presubmit_fetch
    _replay_presubmit_live "the background fetch had not finished after a ${waited}s wait at the first case (it is stopped)"
    ;;
  "${REPLAY_PRESUBMIT_FETCH_TIMED_OUT}")
    _replay_presubmit_live "the background fetch ran past its ${REPLAY_PRESUBMIT_FETCH_MAX_SECONDS}s bound and was stopped"
    ;;
  *)
    _replay_presubmit_live "the fetch brought no answer, refused what it found, or could not list the records (exit ${verdict}; the summary line above names the class; list_failed_permission_denied means this runner has no read access to gs://${REPLAY_CACHE_BUCKET})"
    ;;
  esac
  return "${REPLAY_PRESUBMIT_AWAIT_LIVE}"
}

prepare_replay_presubmit_cache() {
  [ "${EVAL_REPLAY_PRESUBMIT:-${REPLAY_PRESUBMIT_DEFAULT}}" = "true" ] || return 0
  if ! resolve_replay_shadow; then
    stop_replay_presubmit_fetch
    _replay_presubmit_live "the setting above is refused"
    return 0
  fi
  [ "${REPLAY_PRESUBMIT_ACTIVE}" = "true" ] || return 0
  local repo namespace="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}" deployed work background="" awaited=0
  repo="$(git -C "${REPLAY_CHECKOUT_DIR}" rev-parse --show-toplevel 2>/dev/null)" || repo=""
  if [ -z "${repo}" ] || ! resolve_replay_presubmit_cases "${repo}"; then
    stop_replay_presubmit_fetch
    _replay_presubmit_live "could not read ${REPLAY_PRESUBMIT_CASES_FILE} at PULL_BASE_SHA"
    return 0
  fi
  # An empty list: the deploy installed shadow mode, and the line above says so.
  [ -n "${REPLAY_PRESUBMIT_CASES}" ] || return 0
  deployed="$(_replay_shadow_deployed_mode "${namespace}")" || deployed="${REPLAY_SHADOW_MODE_UNREADABLE}"
  if [ "${deployed}" != "${REPLAY_MODE_REPLAY}" ]; then
    stop_replay_presubmit_fetch
    _replay_presubmit_live "${REPLAY_SHADOW_DEPLOYMENT} reads mode '${deployed}', not ${REPLAY_MODE_REPLAY}, so there is nothing to seed"
    return 0
  fi
  if _replay_presubmit_fetch_adopt; then
    if _replay_presubmit_fetch_matches "${REPLAY_PRESUBMIT_FETCH_DIR}"; then
      background="${REPLAY_PRESUBMIT_FETCH_DIR}"
    else
      echo "WARNING: replay in presubmits: the background fetch was started for another base or case list; it is stopped, and the fetch runs here." >&2
      stop_replay_presubmit_fetch
    fi
  elif [ -n "${REPLAY_PRESUBMIT_FETCH_REFUSAL}" ]; then
    echo "WARNING: replay in presubmits: the background fetch is not used: ${REPLAY_PRESUBMIT_FETCH_REFUSAL}; the fetch runs here." >&2
  fi
  # The seed and the collector always run from this shell's own extract of the
  # base; a background fetch's directory is read only for its cache.
  if ! work="$(mktemp -d)"; then
    stop_replay_presubmit_fetch
    _replay_presubmit_live "no directory to fetch the cache into"
    return 0
  fi
  if ! _replay_presubmit_extract_base "${repo}" "${work}"; then
    stop_replay_presubmit_fetch
    rm -rf "${work}"
    _replay_presubmit_live "could not extract ${REPLAY_PRESUBMIT_BASE_SCRIPTS_DIR} at PULL_BASE_SHA=${PULL_BASE_SHA}"
    return 0
  fi
  REPLAY_KEEP_DIR="${work}/keep"
  REPLAY_LANE_SEED_DIR="${work}/cache"
  REPLAY_SHADOW_COLLECTOR_SCRIPT="${work}/base/${REPLAY_PRESUBMIT_BASE_SCRIPTS_DIR}/collect_shadow.py"
  if [ -n "${background}" ]; then
    _replay_presubmit_await_fetch "${background}" || awaited=$?
    if [ "${awaited}" -eq 0 ]; then
      REPLAY_LANE_SEED_DIR="${background}/cache"
    elif [ "${awaited}" -ne "${REPLAY_PRESUBMIT_AWAIT_REFETCH}" ]; then
      return 0
    fi
  fi
  if [ -z "${background}" ] || [ "${awaited}" -eq "${REPLAY_PRESUBMIT_AWAIT_REFETCH}" ]; then
    _replay_presubmit_fetch_argv "${work}"
    echo "Replay in presubmits: fetching from gs://${REPLAY_CACHE_BUCKET} the last ${REPLAY_LANE_CACHE_MAX_AGE_HOURS}h of trusted nightlies' answers, at PULL_BASE_SHA's normalizer version, from builds that graded ${REPLAY_PRESUBMIT_CASES}"
    if ! python3 "${REPLAY_PRESUBMIT_FETCH_ARGV[@]}" < /dev/null; then
      _replay_presubmit_live "the fetch brought no answer, refused what it found, or could not list the records (the summary line above names the class; list_failed_permission_denied means this runner has no read access to gs://${REPLAY_CACHE_BUCKET})"
      # Whatever a failed fetch left behind is not seeded later.
      rm -rf "${REPLAY_LANE_SEED_DIR:?}"
      mkdir -p "${REPLAY_LANE_SEED_DIR}"
      return 0
    fi
  fi
  if ! _replay_seed_once "${REPLAY_SHADOW_COLLECTOR_SCRIPT}" "${REPLAY_KEEP_DIR}" "${REPLAY_LANE_SEED_DIR}"; then
    echo "WARNING: replay in presubmits: no live proxy pod was running, or one did not take the cache (the lines above count them); the run goes on: a pod that took it serves the listed cases, the collector seeds the others at their turn, and until then their requests go live." >&2
    return 0
  fi
  echo "Replay in presubmits: the cache is in every live proxy pod; the collector, PULL_BASE_SHA's, seeds any pod that replaces one."
  return 0
}

# Asks the collector for its last pass (TERM). Returns at once, so the EXIT
# trap's other captures run while that pass does; wait_replay_shadow_collector
# then waits for it. Both are no-ops when no collector was started.
signal_replay_shadow_collector() {
  [ -n "${REPLAY_SHADOW_COLLECTOR_PID}" ] || return 0
  kill -TERM "${REPLAY_SHADOW_COLLECTOR_PID}" 2>/dev/null || true
  return 0
}

# Waits up to REPLAY_SHADOW_COLLECTOR_STOP_WAIT_SECONDS for the collector to
# exit, then kills it. Polled, since a disowned process cannot be `wait`ed.
wait_replay_shadow_collector() {
  [ -n "${REPLAY_SHADOW_COLLECTOR_PID}" ] || return 0
  local pid="${REPLAY_SHADOW_COLLECTOR_PID}" waited=0
  local limit="${REPLAY_SHADOW_COLLECTOR_WAIT_SECONDS:-${REPLAY_SHADOW_COLLECTOR_STOP_WAIT_SECONDS}}"
  REPLAY_SHADOW_COLLECTOR_PID=""
  kill -TERM "${pid}" 2>/dev/null || true
  while kill -0 "${pid}" 2>/dev/null && (( waited < limit )); do
    sleep "${REPLAY_SHADOW_COLLECTOR_POLL_SECONDS}"
    waited=$((waited + REPLAY_SHADOW_COLLECTOR_POLL_SECONDS))
  done
  if kill -0 "${pid}" 2>/dev/null; then
    echo "WARNING: the shadow proxy's collector did not finish its last pass in ${limit}s; stopped." >&2
    kill -KILL "${pid}" 2>/dev/null || true
  fi
  return 0
}

# ─── Agent Pod Watch (the eval's lifetime) ───────────────────────────────────
# Re-opens `"$@"` whenever the apiserver closes it, appending to `out`, until
# TERM or until `parent` is gone. The kubectl runs as a child and is killed by
# the trap: killing only this loop would orphan a watch that never ends.
_agent_pod_watch_loop() {
  local parent="$1" out="$2"
  shift 2
  local child="" pause="" only=() opened=0 rc=0
  trap 'kill ${child} ${pause} 2>/dev/null; exit 0' TERM
  while kill -0 "${parent}" 2>/dev/null; do
    opened=${SECONDS}
    "$@" ${only[@]+"${only[@]}"} >> "${out}" 2>&1 &
    child=$!
    rc=0
    wait "${child}" || rc=$?
    child=""
    if (( rc == 0 && SECONDS - opened >= AGENT_DIAG_WATCH_HEALTHY_SECONDS )); then
      # Every open lists everything before it watches. After a held open the
      # stream is continuous but for one kubectl restart, and a reprint per
      # cut would push the record out of the byte cap.
      only=(--watch-only)
      continue
    fi
    # Anything else means the watch could not be held (unreachable, 5xx, auth):
    # the stream has a gap of unknown length, so the next open lists again.
    only=()
    # Backgrounded and waited on, not run in the foreground: bash defers a
    # trap until a foreground command returns, which held every exit for the
    # whole pause.
    sleep "${AGENT_DIAG_WATCH_RESTART_SECONDS}" &
    pause=$!
    wait "${pause}" || true
    pause=""
  done
}

# Streams the log of each AgentProfile worker pod in `ns` into `dir`, one file
# per pod, until TERM or until `parent` is gone (the A2A_DIAG_PROFILE_FOLLOW_
# constants say what and why). `ctx` is the kube context, or empty. The
# listing carries the watch's request timeout; the streams carry none. Every
# stream is a pid in `followers`, and the trap and the loop's own end kill
# exactly those, never a bare `wait` or a name match: a stream outlives its
# pod's container only until the apiserver ends it, and a stuck one must not
# hold the snapshot.
_profile_log_follow_loop() {
  local parent="$1" dir="$2" ns="$3" ctx="$4" timeout="$5"
  local ctx_args=()
  [ -z "${ctx}" ] || ctx_args=(--context "${ctx}")
  # Never errexit here: a failed write (a full /tmp) must not end the loop
  # before it kills its streams.
  set +e
  local followers=() live=() pause="" line pod rest profile phase base pid followed=0 tries
  trap 'kill ${followers[@]+"${followers[@]}"} ${pause} 2>/dev/null; exit 0' TERM
  : > "${dir}/followed.txt"
  while kill -0 "${parent}" 2>/dev/null; do
    while IFS= read -r line; do
      [[ "${line}" == *$'\t'* ]] || continue
      pod="${line%%$'\t'*}"
      rest="${line#*$'\t'}"
      profile="${rest%%$'\t'*}"
      phase="${rest#*$'\t'}"
      [ -n "${pod}" ] || continue
      case "${phase}" in Running|Succeeded|Failed) ;; *) continue ;; esac
      base="profile-watch-${profile//[^A-Za-z0-9._-]/_}-${pod//[^A-Za-z0-9._-]/_}"
      if [ -e "${dir}/${base}.log" ]; then
        # Followed already. A stream that ended at once (a blip, or a container
        # not yet serving logs) left only an error line: retry it a bounded
        # number of times. One that ran, or is running, is left alone. A short
        # Job's whole log can be that small too, and its pod still listed while
        # it terminates, so a retry appends: a retry that finds the pod gone
        # must not replace the log it has.
        pid=$(cat "${dir}/${base}.pid" 2>/dev/null)
        tries=$(cat "${dir}/${base}.tries" 2>/dev/null || echo 1)
        if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then continue; fi
        (( $(wc -c < "${dir}/${base}.log" 2>/dev/null || echo 0) < A2A_DIAG_PROFILE_FOLLOW_RETRY_BELOW_BYTES )) || continue
        (( tries < A2A_DIAG_PROFILE_FOLLOW_TRIES )) || continue
      elif (( followed >= A2A_DIAG_PROFILE_FOLLOW_MAX_FOLLOWED )); then
        grep -q '^truncated' "${dir}/followed.txt" 2>/dev/null \
          || echo "truncated: followed the first ${A2A_DIAG_PROFILE_FOLLOW_MAX_FOLLOWED} pods" >> "${dir}/followed.txt"
        continue
      fi
      live=()
      for pid in ${followers[@]+"${followers[@]}"}; do
        kill -0 "${pid}" 2>/dev/null && live+=("${pid}")
      done
      (( ${#live[@]} < A2A_DIAG_PROFILE_FOLLOW_MAX_LIVE )) || break
      # Counted only once a stream starts: a retry the live cap held back
      # keeps its tries.
      if [ ! -e "${dir}/${base}.tries" ]; then
        followed=$((followed + 1))
        printf '%s\t%s\n' "${pod}" "${profile}" >> "${dir}/followed.txt"
        echo 1 > "${dir}/${base}.tries"
      else
        echo $((tries + 1)) > "${dir}/${base}.tries"
        echo "--- retry $((tries + 1)) of ${A2A_DIAG_PROFILE_FOLLOW_TRIES}: the stream above ended early ---" >> "${dir}/${base}.log"
      fi
      kubectl ${ctx_args[@]+"${ctx_args[@]}"} logs -f "pod/${pod}" -n "${ns}" --all-containers --prefix \
        --ignore-errors --limit-bytes="${A2A_DIAG_PROFILE_FOLLOW_STREAM_BYTES}" >> "${dir}/${base}.log" 2>&1 &
      followers+=("$!")
      echo "$!" > "${dir}/${base}.pid"
    done < <(kubectl --request-timeout="${timeout}" ${ctx_args[@]+"${ctx_args[@]}"} get pods -n "${ns}" \
      -l "${A2A_DIAG_PROFILE_LABEL}" -o jsonpath="${A2A_DIAG_PROFILE_FOLLOW_JSONPATH}" 2>/dev/null || true)
    sleep "${A2A_DIAG_PROFILE_FOLLOW_POLL_SECONDS}" &
    pause=$!
    wait "${pause}" || true
    pause=""
  done
  kill ${followers[@]+"${followers[@]}"} 2>/dev/null || true
}

# Starts the pod and event watches the AGENT_DIAG_ header describes, pinned to
# AGENT_CLUSTER_CONTEXT. Call once the context is known; a second call is a
# no-op. `disown` for the reason the Boskos heartbeat gives in ci-eval-pr.sh:
# the fan-out sizes its lanes with `jobs -rp`. The loops' own output goes to
# /dev/null, for the other reason hack/boskos_heartbeat.sh gives: a process
# still holding the job's stdout after the eval is SIGKILLed keeps the Prow
# job open. Never fails the caller.
AGENT_DIAG_WATCH_PIDS=""
AGENT_DIAG_WATCH_DIR=""
start_agent_pod_watch() {
  [ -z "${AGENT_DIAG_WATCH_PIDS}" ] || return 0
  local ns="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}"
  local kctl=(kubectl --request-timeout="${AGENT_DIAG_WATCH_REQUEST_TIMEOUT}")
  if [ -n "${AGENT_CLUSTER_CONTEXT:-}" ]; then
    kctl+=(--context "${AGENT_CLUSTER_CONTEXT}")
  fi
  AGENT_DIAG_WATCH_DIR=$(mktemp -d) || return 0
  _agent_pod_watch_loop "$$" "${AGENT_DIAG_WATCH_DIR}/pods" \
    "${kctl[@]}" get pods -n "${ns}" --watch -o custom-columns="${AGENT_DIAG_WATCH_POD_COLUMNS}" \
    >/dev/null 2>&1 &
  AGENT_DIAG_WATCH_PIDS="$!"
  disown "$!" 2>/dev/null || true
  _agent_pod_watch_loop "$$" "${AGENT_DIAG_WATCH_DIR}/events" \
    "${kctl[@]}" get events -n "${ns}" --watch -o custom-columns="${AGENT_DIAG_WATCH_EVENT_COLUMNS}" \
    >/dev/null 2>&1 &
  AGENT_DIAG_WATCH_PIDS="${AGENT_DIAG_WATCH_PIDS} $!"
  disown "$!" 2>/dev/null || true
  mkdir -p "${AGENT_DIAG_WATCH_DIR}/profile-logs" 2>/dev/null || true
  _profile_log_follow_loop "$$" "${AGENT_DIAG_WATCH_DIR}/profile-logs" "${ns}${A2A_DIAG_PROFILES_NAMESPACE_SUFFIX}" \
    "${AGENT_CLUSTER_CONTEXT:-}" "${AGENT_DIAG_REQUEST_TIMEOUT}" \
    >/dev/null 2>&1 &
  AGENT_DIAG_WATCH_PIDS="${AGENT_DIAG_WATCH_PIDS} $!"
  disown "$!" 2>/dev/null || true
  return 0
}

# Stops the watches and keeps their tails. Only the first call after a start
# writes, so the failure dumper's second call leaves the files in place.
_stop_agent_pod_watch() {
  local artifact_dir="$1"
  [ -n "${AGENT_DIAG_WATCH_PIDS}" ] || return 0
  local pid
  for pid in ${AGENT_DIAG_WATCH_PIDS}; do
    kill "${pid}" 2>/dev/null || true
  done
  AGENT_DIAG_WATCH_PIDS=""
  tail -c "${AGENT_DIAG_LOG_MAX_BYTES}" "${AGENT_DIAG_WATCH_DIR}/pods" \
    > "${artifact_dir}/agent-pods-watch.txt" 2>/dev/null || true
  tail -c "${AGENT_DIAG_LOG_MAX_BYTES}" "${AGENT_DIAG_WATCH_DIR}/events" \
    > "${artifact_dir}/agent-events-watch.txt" 2>/dev/null || true
  local follow="${AGENT_DIAG_WATCH_DIR}/profile-logs" log
  if [ -d "${follow}" ]; then
    cp "${follow}/followed.txt" "${artifact_dir}/profile-watch-pods.txt" 2>/dev/null || true
    for log in "${follow}"/profile-watch-*.log; do
      [ -e "${log}" ] || continue
      tail -c "${A2A_DIAG_PROFILE_FOLLOW_KEEP_BYTES}" "${log}" \
        > "${artifact_dir}/${log##*/}" 2>/dev/null || true
      (( $(wc -c < "${log}" 2>/dev/null || echo 0) < A2A_DIAG_PROFILE_FOLLOW_STREAM_BYTES )) \
        || echo "cut: ${log##*/} is at least the per-container stream cap; its end may be missing" \
          >> "${artifact_dir}/profile-watch-pods.txt" 2>/dev/null || true
    done
  fi
}

# ─── Agent Pod Diagnostics (runs on PASS as well as on failure) ───────────────
# The AGENT_DIAG_ constants above say what and why. Same contract as
# collect_gateway_log: every command ends in `|| true`, so `$?` is left for
# the dumper and an unreachable cluster costs these files and nothing else;
# pinned to AGENT_CLUSTER_CONTEXT for the same reason. A `--previous` read of
# a container that never restarted writes kubectl's "not found" into its file,
# which is the answer, not an error. The bridge files are written only when
# the Deployment declares the sidecar, so a pod without one gains no empty files.
# Runs once per process: the eval's trap takes it and the failure dumper's
# second call returns at once, rather than repeating every read against a
# cluster that may be what failed, inside the deadline's grace. A caller
# that clears AGENT_DIAG_COLLECTED and sets AGENT_DIAG_PREFIX gets a second
# snapshot under the prefix beside the first; nothing in the tree sets the
# prefix now (the rollback round trip did), and
# tests/test_ci_a2a_component_logs.py keeps the contract.
AGENT_DIAG_COLLECTED=""
AGENT_DIAG_PREFIX=""
collect_agent_pod_diagnostics() {
  [ -z "${AGENT_DIAG_COLLECTED}" ] || return 0
  AGENT_DIAG_COLLECTED=1
  local prefix="${AGENT_DIAG_PREFIX:-}"
  local artifact_dir="${ARTIFACTS:-/tmp/artifacts}"
  local ns="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}"
  local kctl=(kubectl --request-timeout="${AGENT_DIAG_REQUEST_TIMEOUT}")
  if [ -n "${AGENT_CLUSTER_CONTEXT:-}" ]; then
    kctl+=(--context "${AGENT_CLUSTER_CONTEXT}")
  fi
  mkdir -p "${artifact_dir}" || true
  _stop_agent_pod_watch "${artifact_dir}"

  "${kctl[@]}" get pods -n "${ns}" -o jsonpath="${AGENT_DIAG_POD_STATUS_JSONPATH}" \
    > "${artifact_dir}/${prefix}agent-pod-status.txt" 2>&1 || true
  "${kctl[@]}" get events -n "${ns}" --sort-by=.lastTimestamp -o wide 2>&1 \
    | tail -n "${AGENT_DIAG_EVENTS_TAIL_LINES}" > "${artifact_dir}/${prefix}k8s-events.txt" || true
  "${kctl[@]}" top pods -n "${ns}" --containers > "${artifact_dir}/${prefix}agent-pod-top.txt" 2>&1 || true

  "${kctl[@]}" logs "${AGENT_DIAG_DEPLOYMENT}" -c "${AGENT_DIAG_AGENT_CONTAINER}" -n "${ns}" \
    --previous --tail="${AGENT_DIAG_LOG_TAIL_LINES}" 2>&1 \
    | last_bytes "${AGENT_DIAG_LOG_MAX_BYTES}" "${artifact_dir}/${prefix}platform-agent-previous.log" || true

  local containers=""
  if ! containers=$("${kctl[@]}" get "${AGENT_DIAG_DEPLOYMENT}" -n "${ns}" \
    -o jsonpath='{.spec.template.spec.containers[*].name}' 2>/dev/null); then
    # Unknown is not absent: try the bridge reads, so their error is on record
    # rather than the run looking like one with no sidecar.
    containers="${AGENT_DIAG_BRIDGE_CONTAINER}"
  fi
  case " ${containers} " in
    *" ${AGENT_DIAG_BRIDGE_CONTAINER} "*)
      "${kctl[@]}" logs "${AGENT_DIAG_DEPLOYMENT}" -c "${AGENT_DIAG_BRIDGE_CONTAINER}" -n "${ns}" \
        --tail="${AGENT_DIAG_LOG_TAIL_LINES}" 2>&1 \
        | last_bytes "${AGENT_DIAG_LOG_MAX_BYTES}" "${artifact_dir}/${prefix}hermes-bridge.log" || true
      "${kctl[@]}" logs "${AGENT_DIAG_DEPLOYMENT}" -c "${AGENT_DIAG_BRIDGE_CONTAINER}" -n "${ns}" \
        --previous --tail="${AGENT_DIAG_LOG_TAIL_LINES}" 2>&1 \
        | last_bytes "${AGENT_DIAG_LOG_MAX_BYTES}" "${artifact_dir}/${prefix}hermes-bridge-previous.log" || true
      ;;
  esac

  collect_a2a_component_logs "${artifact_dir}" "${prefix}" "${ns}" "${kctl[@]}"
}

# ─── A2A Component Logs ──────────────────────────────────────────────────────
# The A2A_DIAG_ constants above say what and why. Called by
# collect_agent_pod_diagnostics, so it inherits that function's once-per-run
# guard, its artifact prefix and its context pin; `$4...` is that function's
# kubectl command line. Same contract: every command ends in `|| true`. An
# install with no pods under either selector gains no log files.
# The pod list goes to a2a-component-pods.txt, so a list that failed (an
# unreachable cluster) is on record rather than looking like no A2A stack.
#
# `--previous` only for a pod with a restarted container. `--all-containers`
# with `--ignore-errors`: without it kubectl stops at the first container of a
# multi-container pod whose read fails (no previous instance, or not started)
# and never reads the rest; with it, outside --follow, kubectl prints the
# error and goes on to the next container. `--prefix` says which container
# each line came from.
collect_a2a_component_logs() {
  local artifact_dir="$1" prefix="$2" ns="$3"
  shift 3
  local kctl=("$@")
  local listing="${artifact_dir}/${prefix}a2a-component-pods.txt"
  {
    "${kctl[@]}" get pods -n "${ns}" -l "${A2A_DIAG_COMPONENT_LABEL}" \
      -o jsonpath="${A2A_DIAG_PODS_JSONPATH}" 2>&1 || true
    "${kctl[@]}" get pods -n "${ns}" -l "${A2A_DIAG_SESSION_SELECTOR}" \
      -o jsonpath="${A2A_DIAG_PODS_JSONPATH}" 2>&1 || true
  } > "${listing}" || true

  local line rest pod component restarts base read_pods=0 read_nats=
  while IFS= read -r line; do
    # Only pod lines: an error kubectl wrote into the listing has no tab.
    [[ "${line}" == *$'\t'* ]] || continue
    # Split by hand: tab is IFS whitespace to `read`, which would merge the
    # empty component field of a session pod into its neighbour.
    pod="${line%%$'\t'*}"
    rest="${line#*$'\t'}"
    component="${rest%%$'\t'*}"
    restarts="${rest#*$'\t'}"
    [ -n "${pod}" ] || continue
    if (( read_pods >= A2A_DIAG_MAX_PODS )); then
      echo "truncated: read the first ${A2A_DIAG_MAX_PODS} pods" >> "${listing}" || true
      break
    fi
    read_pods=$((read_pods + 1))
    component="${component:-${A2A_DIAG_SESSION_COMPONENT}}"
    # Names come from the API, which already restricts them; this keeps a
    # path separator out of a file name regardless.
    base="a2a-${component//[^A-Za-z0-9._-]/_}-${pod//[^A-Za-z0-9._-]/_}"
    "${kctl[@]}" logs "pod/${pod}" -n "${ns}" --all-containers --prefix --ignore-errors \
      --tail="${A2A_DIAG_LOG_TAIL_LINES}" 2>&1 \
      | last_bytes "${A2A_DIAG_LOG_MAX_BYTES}" "${artifact_dir}/${prefix}${base}.log" || true
    case "${restarts}" in
      *[1-9]*)
        "${kctl[@]}" logs "pod/${pod}" -n "${ns}" --all-containers --prefix --ignore-errors \
          --previous --tail="${A2A_DIAG_LOG_TAIL_LINES}" 2>&1 \
          | last_bytes "${A2A_DIAG_LOG_MAX_BYTES}" "${artifact_dir}/${prefix}${base}-previous.log" || true
        ;;
    esac
    if [ "${component}" = "${A2A_DIAG_NATS_COMPONENT}" ]; then
      collect_a2a_nats_monitor "${artifact_dir}" "${prefix}" "${ns}" "${pod}" "${base}" "${kctl[@]}"
      read_nats=1
    fi
  done < <(cat "${listing}" 2>/dev/null || true)
  if [ -n "${read_nats:-}" ]; then
    "${kctl[@]}" get pods -n "${ns}" -l "${A2A_DIAG_COMPONENT_LABEL}=${A2A_DIAG_NATS_COMPONENT}" \
      -o jsonpath="${A2A_DIAG_NATS_IMAGES_JSONPATH}" > "${artifact_dir}/${prefix}a2a-nats-images.txt" 2>&1 || true
  fi
  collect_a2a_profile_logs "${artifact_dir}" "${prefix}" "${ns}${A2A_DIAG_PROFILES_NAMESPACE_SUFFIX}" "${kctl[@]}"
  return 0
}

# collect_a2a_profile_logs keeps the log of every AgentProfile worker pod still
# in the profiles namespace (the A2A_DIAG_PROFILE_ constants above say which
# and why), previous instance included for a restarted container. Same
# contract as collect_a2a_component_logs: every command ends in `|| true`, and
# a namespace with no worker pods, or none at all, gains only the listing.
collect_a2a_profile_logs() {
  local artifact_dir="$1" prefix="$2" ns="$3"
  shift 3
  local kctl=("$@")
  local listing="${artifact_dir}/${prefix}a2a-profile-pods.txt"
  "${kctl[@]}" get pods -n "${ns}" -l "${A2A_DIAG_PROFILE_LABEL}" \
    -o jsonpath="${A2A_DIAG_PROFILE_PODS_JSONPATH}" > "${listing}" 2>&1 || true

  local line rest pod profile restarts base read_pods=0
  while IFS= read -r line; do
    [[ "${line}" == *$'\t'* ]] || continue
    pod="${line%%$'\t'*}"
    rest="${line#*$'\t'}"
    profile="${rest%%$'\t'*}"
    restarts="${rest#*$'\t'}"
    [ -n "${pod}" ] || continue
    if (( read_pods >= A2A_DIAG_MAX_PROFILE_PODS )); then
      echo "truncated: read the first ${A2A_DIAG_MAX_PROFILE_PODS} pods" >> "${listing}" || true
      break
    fi
    read_pods=$((read_pods + 1))
    base="a2a-profile-${profile//[^A-Za-z0-9._-]/_}-${pod//[^A-Za-z0-9._-]/_}"
    "${kctl[@]}" logs "pod/${pod}" -n "${ns}" --all-containers --prefix --ignore-errors \
      --tail="${A2A_DIAG_LOG_TAIL_LINES}" 2>&1 \
      | last_bytes "${A2A_DIAG_LOG_MAX_BYTES}" "${artifact_dir}/${prefix}${base}.log" || true
    case "${restarts}" in
      *[1-9]*)
        "${kctl[@]}" logs "pod/${pod}" -n "${ns}" --all-containers --prefix --ignore-errors \
          --previous --tail="${A2A_DIAG_LOG_TAIL_LINES}" 2>&1 \
          | last_bytes "${A2A_DIAG_LOG_MAX_BYTES}" "${artifact_dir}/${prefix}${base}-previous.log" || true
        ;;
    esac
  done < <(cat "${listing}" 2>/dev/null || true)
  return 0
}

# collect_a2a_nats_monitor reads one bus server's monitoring endpoints
# (A2A_DIAG_NATS_MONITOR_PATHS) from inside its pod, one file each:
# <base>-<path>.json, and the head of its server log, <base>-head.log
# (A2A_DIAG_NATS_HEAD_MAX_BYTES). Same contract as its caller: every command
# ends in `|| true`, so a server that doesn't answer leaves the error in its
# file.
collect_a2a_nats_monitor() {
  local artifact_dir="$1" prefix="$2" ns="$3" pod="$4" base="$5"
  shift 5
  local kctl=("$@")
  local path
  local bound=(timeout --foreground "${A2A_DIAG_NATS_EXEC_BOUND_SECONDS}")
  command -v timeout >/dev/null 2>&1 || bound=()
  for path in ${A2A_DIAG_NATS_MONITOR_PATHS}; do
    ${bound[@]+"${bound[@]}"} "${kctl[@]}" exec "pod/${pod}" -n "${ns}" -c "${A2A_DIAG_NATS_CONTAINER}" -- \
      wget -qO- -T "${A2A_DIAG_NATS_WGET_TIMEOUT_SECONDS}" "${A2A_DIAG_NATS_MONITOR_URL}/${path}" 2>&1 \
      | last_bytes "${A2A_DIAG_NATS_READ_MAX_BYTES}" "${artifact_dir}/${prefix}${base}-${path}.json" || true
  done
  "${kctl[@]}" logs "pod/${pod}" -n "${ns}" -c "${A2A_DIAG_NATS_CONTAINER}" \
    --limit-bytes="${A2A_DIAG_NATS_HEAD_MAX_BYTES}" \
    >"${artifact_dir}/${prefix}${base}-head.log" 2>&1 || true
  # kubectl serves the container's current log file only, which the kubelet
  # rotates at 10Mi: past a rotation the head is the newest file's start, not
  # the bring-up. Say so in the file rather than let it pass for one.
  grep -q "Starting nats-server" "${artifact_dir}/${prefix}${base}-head.log" 2>/dev/null \
    || echo "# no 'Starting nats-server' line: the log rotated, or the read failed; this is not the server's bring-up" \
      >>"${artifact_dir}/${prefix}${base}-head.log" || true
  return 0
}

# ─── Shared Artifact Collection Handler for Prow Job Failures ───────────────────
dump_prow_artifacts_on_failure() {
  local exit_code=$?
  if [ "$exit_code" -ne 0 ]; then
    local artifact_dir="${ARTIFACTS:-/tmp/artifacts}"
    mkdir -p "${artifact_dir}"
    echo "⚠️ Script failed (exit code ${exit_code}). Dumping diagnostics and logs to Prow artifacts (${artifact_dir})..."
    local ns="${TARGET_NAMESPACE:-${NAMESPACE:-kubeagents-system}}"
    
    # 1. Pipeline Summary & Cloud Build / Port-Forward Diagnostics (works even if kubectl fails)
    {
      echo "=== EXIT CODE: ${exit_code} ==="
      echo "=== TIMESTAMP: $(date -u +'%Y-%m-%dT%H:%M:%SZ') ==="
      echo "=== ACTIVE KUBECTL CONTEXT ==="
      kubectl config current-context 2>&1 || true
      echo "=== RECENT CLOUD BUILDS ==="
      gcloud builds list --project="${PROJECT_ID}" --limit=5 2>&1 || true
      echo "=== PORT FORWARD LOG (/tmp/pf-inject.log, the connectivity check) ==="
      cat /tmp/pf-inject.log 2>&1 || true
    } > "${artifact_dir}/ci-failure-summary.txt" 2>&1 || true

    # 2. Current running & previous crashed pod logs (crucial for rollout deadline / CrashLoopBackOff failures).
    #    The running pod's log is the every-run capture above, taken here for a
    #    caller without a green-path collector (ci-deploy.sh); in a process that
    #    already took it (ci-eval-pr.sh) the collector keeps that first capture.
    #    The previous agent container (platform-agent-previous.log), the
    #    bridge sidecar, pod restarts and events come from the every-run
    #    collector, called here for the same reason, with its bounds.
    collect_gateway_log
    collect_agent_pod_diagnostics
    kubectl logs deployment/kube-agents-controller-manager -n "${ns}" --tail=1000 > "${artifact_dir}/controller-manager.log" 2>&1 || true
    # The model path runs through LiteLLM, and with vertex_ai its failure
    # domain (Workload Identity token fetch, aiplatform 403s, model 404s)
    # is visible only in its pods' log -- the gateway just relays the text.
    # The every-run collector, called here for the same reason as the two
    # above; a process that already took it keeps that capture.
    collect_litellm_log
    # The gateway capture above reads the pod's default container (platform-agent);
    # a dropped port-forward stream is only visible from the auth sidecar's side.
    kubectl logs deployment/platform-agent-gateway -c agent-api-auth -n "${ns}" --tail=2000 > "${artifact_dir}/agent-api-auth.log" 2>&1 || true
    # The broker's log and one metrics scrape: the every-run collector, called
    # here for the same reason as the three above; a process that already
    # took them keeps that capture.
    collect_credential_proxy_evidence
    # Konnectivity/tunnel churn shows up as kube-system events, not in "${ns}".
    kubectl get events -n kube-system --sort-by=.lastTimestamp 2>&1 | tail -100 > "${artifact_dir}/kube-system-events.txt" 2>&1 || true

    # 3. Detailed Pod Descriptions & K8s Events (explains image pull errors, scheduling blocks, OOMKilled, probe failures)
    kubectl describe pods -n "${ns}" > "${artifact_dir}/k8s-pod-descriptions.txt" 2>&1 || true
    kubectl get pods,svc,events -n "${ns}" -o wide > "${artifact_dir}/k8s-cluster-status.txt" 2>&1 || true

    # 4. Devops-bench Evaluation Results used to be copied here. They now come
    #    from collect_bench_results() above, which runs on green too. Callers
    #    that want both must call it FIRST -- see the note on that function.
    collect_bench_results
  fi
}

# ─── The fleet-audit lane (#7832) ─────────────────────────────────────────────
# The scheduled-audit canaries (hack/eval/fleet-audit-lane-cases.txt) need an
# install with the fleet-audit profile and the cluster profile's `unattended`
# tier, and no lane renders that by default. They ride the nightly's main-c
# shard, which hack/ci-eval-pr.sh and hack/ci-deploy.sh both read from here:
# EVAL_FLEET_AUDIT_LANE turns on for EVAL_TIER=nightly with
# EVAL_NIGHTLY_PART=main-c and is off everywhere else. A value the
# environment already sets wins (a held twin forces it).
readonly FLEET_AUDIT_LANE_PART="main-c"
if [ -z "${EVAL_FLEET_AUDIT_LANE:-}" ]; then
  if [ "${EVAL_TIER:-}" = "nightly" ] && [ "${EVAL_NIGHTLY_PART:-}" = "${FLEET_AUDIT_LANE_PART}" ]; then
    EVAL_FLEET_AUDIT_LANE="true"
  else
    EVAL_FLEET_AUDIT_LANE="false"
  fi
fi
export EVAL_FLEET_AUDIT_LANE
