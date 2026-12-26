#!/bin/bash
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

# The heavy-list-caller stack's wait: it returns once Cloud Logging holds, in
# the last ten minutes, at least WAIT_MIN_COUNT cluster-wide ConfigMap lists
# from the planted lister, so the audit the case runs next counts the caller
# at or above the check's threshold.
#
# It asks Cloud Logging what the audit's check asks: the planted cluster's API
# server request log, LIST lines only (the collector's filter), narrowed to the
# lister's own path and user agent so GKE's own callers do not answer it, and
# to answered requests. No
# such count before the timeout fails the apply: the plant did not take, or
# the cluster does not write the log. Inputs arrive as WAIT_* variables from
# main.tf beside this file.
# Run against a stub gcloud by tests/test_heavy_list_caller_stack.py, which
# also holds the filter and the window below equal to the collector's.
set -euo pipefail

readonly WAIT_POLL_SECONDS="${WAIT_POLL_SECONDS:-30}"
readonly WAIT_WINDOW="10m"
readonly WAIT_LIST_PATH="/api/v1/configmaps"
readonly WAIT_USER_AGENT_PREFIX="curl/"
# Answered lists only: the check also counts a 5xx, so a wait on 2xx alone is
# the stricter of the two, and a refused plant (a broken role) fails the apply.
readonly WAIT_ANSWERED=" resp=2"
readonly WAIT_PLANT_NAMESPACE="inventory-sync"
readonly WAIT_PLANT_WORKLOAD="inventory-poller"

wait_require() { # <name>: the variable must be set and non-empty
  if [ -z "${!1:-}" ]; then
    echo "ERROR: $1 is not set; the stack's provisioner passes it." >&2
    exit 1
  fi
}

# How many of the lister's cluster-wide ConfigMap lists the window holds, up
# to WAIT_MIN_COUNT.
wait_count() {
  gcloud logging read \
    "resource.type=\"k8s_control_plane_component\" AND resource.labels.cluster_name=\"$WAIT_CLUSTER\" AND resource.labels.location=\"$WAIT_LOCATION\" AND resource.labels.component_name=\"apiserver\" AND jsonPayload.message:\"verb=\\\"LIST\\\"\" AND NOT jsonPayload.message:\"/namespaces/\" AND jsonPayload.message:\"URI=\\\"$WAIT_LIST_PATH\\\"\" AND jsonPayload.message:\"userAgent=\\\"$WAIT_USER_AGENT_PREFIX\" AND jsonPayload.message:\"$WAIT_ANSWERED\"" \
    --project "$WAIT_PROJECT" --freshness "$WAIT_WINDOW" --limit "$WAIT_MIN_COUNT" --format "value(insertId)" | grep -c . || true
}

wait_require WAIT_PROJECT; wait_require WAIT_CLUSTER; wait_require WAIT_LOCATION
wait_require WAIT_MIN_COUNT; wait_require WAIT_TIMEOUT_SECONDS

while true; do
  count=$(wait_count)
  if [ "$count" -ge "$WAIT_MIN_COUNT" ]; then
    echo "Cloud Logging holds $count cluster-wide ConfigMap lists from the lister on $WAIT_CLUSTER in the last $WAIT_WINDOW."
    exit 0
  fi
  if [ "$SECONDS" -ge "$WAIT_TIMEOUT_SECONDS" ]; then
    echo "ERROR: after ${WAIT_TIMEOUT_SECONDS}s Cloud Logging holds $count of $WAIT_MIN_COUNT cluster-wide ConfigMap lists from the lister on $WAIT_CLUSTER in the last $WAIT_WINDOW. The plant did not take (read the log of Deployment $WAIT_PLANT_WORKLOAD in namespace $WAIT_PLANT_NAMESPACE), or the cluster does not write its API server request log." >&2
    exit 1
  fi
  sleep "$WAIT_POLL_SECONDS"
done
