#!/bin/sh
# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# /usr/local/bin/kubectl in the worker image (a2a/Dockerfile.worker).
#
# With KUBE_PROXY_URL (a session pod with the cluster view, or a profile worker
# the operator routes through kube-proxy, where the URL is worker-adapter's
# loopback), stock kubectl runs against <agent>-kube-proxy, in steps:
#   1. the kubeconfig context is ensured, as before, and a KUBECONFIG that names
#      one missing file, with nothing else naming a cluster, is refused (#7965);
#   2. on a pod where the admission can refuse nothing (all_fast below: not gVisor, and
#      a memory limit at or above the figure the image build wrote for the tier the
#      gateway names, so the tier's largest read fits), every argv execs kubectl directly.
#      Elsewhere, an argv the admission never charges (another verb, a named object, a
#      watch, --raw, a file, or a list of known namespaced kinds without -A), judged in
#      the shell without a fork, execs kubectl directly, as before. Any other argv, or
#      one the shell is unsure of, runs under the memory admission (kubectl-admit.py),
#      exec'd, so a signal sent to this pid reaches it. The admission in turn
#      execs kubectl, or, for a read it charges, runs kubectl as its child and
#      forwards TERM, INT and HUP to it; either way its exit code is kubectl's.
#      On a session pod it never refuses a command for being busy
#      (KUBECTL_ADMIT_ON_BUSY=run); it refuses only a read larger than the pod
#      could ever hold;
#   3. when the pod has been told kube-proxy is read-only (KUBE_PROXY_MODE, which the
#      gateway sets on a session pod and the operator on a routed profile worker) and the
#      adapter has named a record file (CREDENTIAL_PROXY_REFUSAL_FILE), step 2's
#      command runs as a child instead of being exec'd, on either path, and after a
#      non-zero exit the broker client records a write attempt if the argv tried a
#      change (credential_proxy_client.record_kubectl_write_attempt). It reads the
#      argv and the exit code, never kubectl's output. Otherwise nothing follows
#      kubectl.
# The wrapper exits with kubectl's code.
#
# Without KUBE_PROXY_URL, a broker URL sends kubectl to the broker (a profile
# worker the operator has not routed through kube-proxy), and with neither
# kubectl runs as installed.
#
# Wherever this wrapper runs the kubectl in this image (every path but the broker's),
# it first names the image's preferences file in KUBERC (KUBERC_FILE below, from
# deploy/sandbox/kubectl-kuberc.yaml). kubectl 1.36 prints no Events for a describe
# that matches more than one object unless --show-events is given, and the file's
# one entry defaults `describe` to --show-events=true. The file is root-owned and
# holds no other default and no alias. The variable is set here on every call, so a
# KUBERC the caller exported, or a ~/.kube/kuberc the caller wrote, is not read.
# KUBECTL_KUBERC is unset beside it: a kubectl before 1.38 reads no preferences at
# all when that is false, and it looks there before it looks at KUBERC, so a
# caller's export of it would turn the default off for every later call.
# --kuberc on the command line is not refused here: kubectl takes the flag ahead of
# the variable, as it did before this file existed. A caller here already chooses
# every flag on its own command line, and the cluster credential is held at
# kube-proxy. The broker's path is not touched: the credential proxy refuses
# --kuberc and runs its own kubectl with preferences off.

readonly REAL_KUBECTL=/usr/local/libexec/kubectl
readonly CLIENT=/opt/credential-proxy/libexec/credential-proxy-exec
readonly KUBERC_FILE=/usr/local/share/kube-agents/kubectl-kuberc.yaml

# Whether kubectl-admit.py would pass this argv through uncharged (exit 0), read as its
# parse() reads it: a verb other than get or describe, a named object, --raw, a watch or a
# file. A get or describe listing only the known namespaced kinds below, with no -A, is
# uncharged too. Anything else, an unknown flag or kind included, exits 1: the admission
# decides. Case and parameter expansion only, so this costs no fork.
uncharged() {
  verb='' kind='' skip='' list='' rest=''
  for a do
    case $a in
    get | describe) rest=1 ;;
    esac
  done
  case $rest in
  '') return 0 ;; # no word can be the verb get or describe
  esac
  for a do
    case $skip in
    1)
      skip=''
      continue
      ;;
    esac
    case $a in
    -A | --all-namespaces* | -[!-]*A* | --watch=* | --watch-only=* | -h | --help* | -- | -) return 1 ;;
    --raw | -f | --filename | -k | --kustomize)
      list=no
      skip=1
      ;;
    --raw=* | --filename=* | --kustomize=* | -f?* | -k?* | -w | --watch | --watch-only) list=no ;;
    -[olnLcsv]) skip=1 ;;
    -[olnLcsv]?* | --*=*) ;;
    --namespace | --context | --kubeconfig | --cluster | --user | --server | --token | --as | --as-group | \
      --as-uid | --certificate-authority | --client-certificate | --client-key | --tls-server-name | \
      --username | --password | --request-timeout | --cache-dir | --kuberc | --v | --vmodule | \
      --log-flush-frequency | --profile | --profile-output | --selector | --field-selector | --output | \
      --template | --sort-by | --label-columns | --chunk-size | --subresource | --proxy-url) skip=1 ;;
    --no-headers | --show-labels | --show-kind | --ignore-not-found | --show-managed-fields | \
      --insecure-skip-tls-verify | --warnings-as-errors | --match-server-version) ;;
    -*) return 1 ;;
    *)
      case $verb in
      '')
        verb=$a
        case $a in
        get | describe) ;;
        *) return 0 ;;
        esac
        ;;
      *)
        case $kind in
        '') kind=$a ;;
        *) return 0 ;; # a second word: named objects
        esac
        ;;
      esac
      ;;
    esac
  done
  case $list in
  no) return 0 ;;
  esac
  case $kind in
  *,*/*) return 1 ;;
  */*) return 0 ;; # kind/name
  esac
  rest=$kind
  while :; do
    case ${rest%%,*} in
    pods | pod | po | events | event | ev | services | service | svc | configmaps | configmap | cm | secrets | \
      secret | endpoints | ep | serviceaccounts | serviceaccount | sa | persistentvolumeclaims | \
      persistentvolumeclaim | pvc | deployments | deployment | deploy | statefulsets | statefulset | sts | \
      daemonsets | daemonset | ds | replicasets | replicaset | rs | jobs | job | cronjobs | cronjob | cj | \
      networkpolicies | networkpolicy | netpol | roles | role | rolebindings | rolebinding) ;;
    *) return 1 ;; # empty, all, cluster-scoped, a group suffix, a CRD or unknown
    esac
    case $rest in
    *,*) rest=${rest#*,} ;;
    *) return 0 ;;
    esac
  done
}

# Whether $1 is a decimal the guard would read, of at most 18 digits (so shell arithmetic, 64-bit
# in dash, cannot overflow) and no leading zero (no octal), and at least $2. Else false.
at_least() {
  case $1 in
  '' | 0* | *[!0-9]*) return 1 ;;
  esac
  [ ${#1} -le 18 ] && [ $(($1 >= $2)) -eq 1 ]
}

# Whether the admission could refuse no command on this pod, so every one may run kubectl
# directly. On a session pod (KUBECTL_ADMIT_ON_BUSY=run) its only refusal is a read larger than
# the guard's watermark less the shell's floor; the image build wrote, per cost tier, the smallest
# memory limit at which the tier's largest read fits (deploy/sandbox/kubectl_session_fastpath.py).
# True only when the tier is named and listed there, the kernel is not gVisor (whose watermark
# also falls per process), no limit or tier file overrides what the admission reads, and every
# limit the guard or the admission would take is a decimal at or above the tier's figure: the
# guard's variable when set, and cgroup v2 memory.max, which must be readable. Anything else, an
# unreadable file included, is false, and the paths below apply. Builtins only: no fork.
all_fast() {
  case ${KUBEAGENTS_KUBECTL_COST_TIER:-} in
  '' | [!a-z]* | *[!a-z0-9-]*) return 1 ;;
  esac
  [ ${#KUBEAGENTS_KUBECTL_COST_TIER} -le 32 ] || return 1
  [ -r /usr/local/share/kube-agents/kubectl-session-fastpath ] || return 1
  [ -e /tmp/kube-agents-session/kubectl-cost-tier ] && return 1
  [ -e /tmp/kube-agents-session/memory-limit-bytes ] && return 1
  f_min=''
  while read -r f_tier f_bytes; do
    case $f_tier in
    "$KUBEAGENTS_KUBECTL_COST_TIER")
      f_min=$f_bytes
      break
      ;;
    esac
  done </usr/local/share/kube-agents/kubectl-session-fastpath
  case $f_min in
  '' | 0* | *[!0-9]*) return 1 ;;
  esac
  [ ${#f_min} -le 18 ] || return 1
  f_release=''
  read -r f_release 2>/dev/null </proc/sys/kernel/osrelease
  case $f_release in
  '' | *[Gg][Vv][Ii][Ss][Oo][Rr]*) return 1 ;; # unreadable, or the guard's GVISOR_RELEASE_MARK
  esac
  case ${SANDBOX_MEMORY_LIMIT_BYTES:-} in
  '') ;;
  *) at_least "$SANDBOX_MEMORY_LIMIT_BYTES" "$f_min" || return 1 ;;
  esac
  f_max=''
  read -r f_max 2>/dev/null </sys/fs/cgroup/memory.max
  at_least "$f_max" "$f_min"
}

if [ -n "${KUBE_PROXY_URL:-}" ]; then
  # Before any path below: each one runs kubectl, directly or under the admission.
  export KUBERC="$KUBERC_FILE"
  unset KUBECTL_KUBERC
  case " $* " in
  *" --context"*)
    /usr/local/libexec/kubectl-context-registered "$@" 2>/dev/null || PYTHONDONTWRITEBYTECODE=1 python3 -I "$CLIENT" --ensure-kubectl-context "$@" 2>/dev/null || true
    ;;
  *)
    if [ ! -f "${HOME}/.kube/config" ]; then
      PYTHONDONTWRITEBYTECODE=1 python3 -I "$CLIENT" --ensure-kubectl-context "$@" 2>/dev/null || true
    fi
    # A KUBECONFIG that names one file which doesn't exist leaves kubectl with
    # no cluster, and kubectl then asks localhost:8080. On a profile worker that
    # is worker-adapter's status port, which answers every API path with a
    # plain 404, read back as "the server could not find the requested
    # resource" (#7965). Refused here with the real reason instead. Only when
    # nothing else can name a cluster: no --context (registered above) and no
    # --kubeconfig or --server. Profile workers and session pods mount no
    # service account token, so kubectl has no in-cluster config either. Not for the
    # commands that read no cluster (config, completion, help, plugin,
    # kustomize, options, version --client, --local, --dry-run=client), and a
    # word that only looks like one of them leaves kubectl to run as before.
    case ${KUBECONFIG:-} in
    '' | *:*) ;;
    *)
      if [ ! -e "$KUBECONFIG" ]; then
        refuse=1
        for a do
          case $a in
          --kubeconfig | --kubeconfig=* | --server | --server=* | -s | -s?* | --local | --local=* | --dry-run=client | config | completion | help | plugin | kustomize | options | --client | --client=* | -h | --help) refuse='' ;;
          esac
        done
        if [ -n "$refuse" ]; then
          printf '%s\n' "kubectl: KUBECONFIG names $KUBECONFIG, which does not exist, so no cluster is configured for this command. Fetch the cluster's credentials into it first (gcloud container clusters get-credentials), or unset KUBECONFIG and name the cluster with --context." >&2
          # A refusal is a failure before kubectl reached kube-proxy, which
          # the write-attempt record below counts the same (#6816): under a
          # read-only proxy with a record file, a write argv refused here
          # still stops the turn. The client records only an argv that tried
          # a change.
          case "${KUBE_PROXY_MODE:-}" in
          read-only | read-only-dry-run)
            if [ -n "${CREDENTIAL_PROXY_REFUSAL_FILE:-}" ]; then
              PYTHONDONTWRITEBYTECODE=1 python3 -I "$CLIENT" --record-kubectl-write-attempt 1 "$@" </dev/null || true
            fi
            ;;
          esac
          exit 1
        fi
      fi
      ;;
    esac
    ;;
  esac
  # The write-attempt record (#6816): only when the gateway has said kube-proxy
  # is read-only (KUBE_PROXY_MODE) and the adapter has named a record file does
  # kubectl run as a child, on either path below, so its exit code can be read.
  # The child runs in the foreground: a background job's stdin would be
  # /dev/null, and `kubectl apply -f -` reads stdin. A stop reaches it anyway,
  # through the harness's process group, and the admission forwards signals to
  # a kubectl it runs. After a non-zero exit, the broker client records a write
  # attempt if the argv tried a change
  # (credential_proxy_client.record_kubectl_write_attempt). It reads the argv
  # and the exit code, never kubectl's output. A call that exits 0 starts no
  # Python here. Otherwise the paths below exec, unchanged.
  case "${KUBE_PROXY_MODE:-}" in
  read-only | read-only-dry-run)
    if [ -n "${CREDENTIAL_PROXY_REFUSAL_FILE:-}" ]; then
      if all_fast || uncharged "$@"; then
        "$REAL_KUBECTL" "$@"
        rc=$?
      else
        KUBECTL_ADMIT_RUN_DIR=/tmp/kube-agents-session KUBECTL_ADMIT_GUARD_PATH=/usr/local/libexec/shell-memory-guard KUBECTL_ADMIT_ON_BUSY=run \
          python3 -I /usr/local/libexec/kubectl-admit "$@"
        rc=$?
      fi
      if [ "$rc" -ne 0 ]; then
        PYTHONDONTWRITEBYTECODE=1 python3 -I "$CLIENT" --record-kubectl-write-attempt "$rc" "$@" </dev/null || true
      fi
      exit "$rc"
    fi
    ;;
  esac
  if all_fast || uncharged "$@"; then
    exec "$REAL_KUBECTL" "$@"
  fi
  export KUBECTL_ADMIT_RUN_DIR=/tmp/kube-agents-session KUBECTL_ADMIT_GUARD_PATH=/usr/local/libexec/shell-memory-guard KUBECTL_ADMIT_ON_BUSY=run
  exec python3 -I /usr/local/libexec/kubectl-admit "$@"
fi
if [ -n "${CREDENTIAL_PROXY_URL:-}" ] || [ -n "${CREDENTIAL_PROXY_EXEC_URL:-}" ]; then
  exec "$CLIENT" kubectl "$@"
fi
export KUBERC="$KUBERC_FILE"
unset KUBECTL_KUBERC
exec "$REAL_KUBECTL" "$@"
