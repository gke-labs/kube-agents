#!/usr/bin/env bash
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

# The cluster-scoped half of the ServiceEntry host-collision plant: `plant`
# installs a minimal ServiceEntry CRD on the host cluster, `destroy` removes it. It keeps the
# guards of bench/tf/modules/namespaced-plant for a cluster-scoped object
# (bench/README.md, "Validated Capabilities suite", rule 6): one ownership read
# that never takes an error for "absent", a pre-clear that removes this
# stack's leftover and stops on a foreign owner, `create` and never `apply`,
# a failed plant that removes what it created, and a destroy that deletes
# only this stack's own CRD, and only when no ServiceEntry is left. Inputs
# arrive as SE_* variables from main.tf beside this file. Run against stub
# kubectl and gcloud by tests/test_serviceentry_collision_stack.py.
set -euo pipefail

readonly SE_CRD="serviceentries.networking.istio.io"
readonly SE_LABEL_OWNER="created-by-stack"
readonly SE_ESTABLISH_TIMEOUT="60s"
readonly SE_LEFTOVER_DELETE_TIMEOUT="180s"
readonly SE_DRAIN_ATTEMPTS=36
readonly SE_DRAIN_INTERVAL_S=5
readonly SE_EXIT_SIGNALLED=143
readonly SE_EXIT_USAGE=2

se_require() { # <name>: the variable must be set and non-empty
  if [ -z "${!1:-}" ]; then
    echo "ERROR: $1 is not set; the stack's provisioner passes it." >&2
    exit 1
  fi
}

se_credentials() {
  local project="${SE_PROJECT:-}"
  if [ -z "$project" ]; then
    project="$(gcloud config get-value project 2>/dev/null || true)"
  fi
  if [ -z "$project" ]; then
    echo "ERROR: no project id. Pass project_id or set a gcloud default project." >&2
    exit 1
  fi
  gcloud container clusters get-credentials "$SE_HOST_CLUSTER" \
    --location "$SE_HOST_LOCATION" --project "$project" --quiet
}

# The CRD's owner, read once: prints "" when the CRD is absent, "<name>/<label>"
# when present (the label part empty when it carries none). A read error exits
# non-zero through errexit; it is never read as "absent".
se_owner() {
  kubectl get crd "$SE_CRD" --ignore-not-found \
    -o jsonpath="{.metadata.name}/{.metadata.labels.${SE_LABEL_OWNER}}"
}

# What tells this stack's CRD from an Istio CRD that was applied over a
# leftover and kept its label: the product's serves a status subresource,
# this one none. Prints the subresources of every version; "" for this
# stack's shape. Callers assign the output first and test it after: inside a
# test the read's exit status is dropped, and a failed read would be taken
# for "no subresource".
se_subresources() {
  kubectl get crd "$SE_CRD" --ignore-not-found -o jsonpath='{.spec.versions[*].subresources}'
}

# The ServiceEntries this stack did not create, by name. Deleting a CRD deletes
# every object of its kind, so the CRD goes only when this prints nothing.
se_foreign_objects() {
  kubectl get "$SE_CRD" --all-namespaces -l "${SE_LABEL_OWNER}!=${SE_STACK}" -o name
}

se_plant() {
  se_require SE_HOST_CLUSTER; se_require SE_HOST_LOCATION; se_require SE_STACK
  se_require SE_MANAGED_BY; se_require SE_BUILD_ID; se_require SE_PULL_NUMBER
  # Not locals: the EXIT trap runs after this function has returned.
  se_kubeconfig_dir="$(mktemp -d)"
  se_planted=""
  # A plant that fails after the CRD exists removes it on the way out:
  # Terraform taints the resource and skips its destroy provisioner. The flag
  # is set before the create is sent, and the trap deletes only a CRD that
  # carries this stack's label and still has this stack's shape, so a refused
  # create over a foreign CRD deletes nothing. A shape it cannot read is not
  # this stack's shape.
  se_on_exit() {
    local status=$?
    set +e
    if [ "$status" -ne 0 ] && [ -n "$se_planted" ]; then
      local owner shape
      owner="$(se_owner 2>/dev/null)"
      shape="$(se_subresources 2>/dev/null)" || shape="unread"
      if [ "$owner" = "$SE_CRD/$SE_STACK" ] && [ -z "$shape" ]; then
        echo "Plant failed (exit $status); deleting $SE_CRD so the next run starts clean." >&2
        kubectl delete crd "$SE_CRD" --ignore-not-found --wait=false >&2
      fi
    fi
    rm -rf "$se_kubeconfig_dir"
  }
  trap se_on_exit EXIT
  trap 'exit "$SE_EXIT_SIGNALLED"' TERM INT
  KUBECONFIG="$se_kubeconfig_dir/config"
  export KUBECONFIG
  se_credentials

  # The pre-clear: one read tells the three states apart. A CRD of another
  # owner is a real Istio, or someone's own: the plant stops, and the
  # case does not run on that host.
  local owner
  owner="$(se_owner)"
  if [ -n "$owner" ]; then
    if [ "${owner#*/}" != "$SE_STACK" ]; then
      echo "ERROR: $SE_CRD is already served on $SE_HOST_CLUSTER and was not installed by this stack ($SE_LABEL_OWNER='${owner#*/}'); it will not be touched. A host that runs Istio cannot take this plant." >&2
      exit 1
    fi
    local shape
    shape="$(se_subresources)"
    if [ -n "$shape" ]; then
      echo "ERROR: $SE_CRD carries this stack's label and is not this stack's CRD (it serves a subresource): an Istio install wrote over a leftover. It will not be touched." >&2
      exit 1
    fi
    local foreign
    foreign="$(se_foreign_objects)"
    if [ -n "$foreign" ]; then
      echo "ERROR: a leftover $SE_CRD of this stack holds ServiceEntries it did not create ($foreign); it will not be deleted. Remove them by hand." >&2
      exit 1
    fi
    echo "Found a leftover $SE_CRD from an earlier run; deleting it before planting."
    if ! kubectl delete crd "$SE_CRD" --ignore-not-found --wait=true --timeout="$SE_LEFTOVER_DELETE_TIMEOUT"; then
      echo "ERROR: could not clear the leftover $SE_CRD within $SE_LEFTOVER_DELETE_TIMEOUT." >&2
      exit 1
    fi
  fi

  # A schema that keeps every field, and no status subresource (which is what
  # tells it from Istio's): the collector reads only the objects' spec.
  se_planted=1
  kubectl create -f - <<MANIFEST
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: $SE_CRD
  labels:
    managed-by: "$SE_MANAGED_BY"
    build-id: "$SE_BUILD_ID"
    pull-number: "$SE_PULL_NUMBER"
    $SE_LABEL_OWNER: "$SE_STACK"
spec:
  group: networking.istio.io
  scope: Namespaced
  names:
    kind: ServiceEntry
    listKind: ServiceEntryList
    plural: serviceentries
    singular: serviceentry
    shortNames: ["se"]
  versions:
    - name: v1beta1
      served: true
      storage: true
      schema:
        openAPIV3Schema:
          type: object
          x-kubernetes-preserve-unknown-fields: true
MANIFEST
  kubectl wait --for condition=established --timeout="$SE_ESTABLISH_TIMEOUT" "crd/$SE_CRD"
  echo "Installed $SE_CRD on $SE_HOST_CLUSTER."
}

se_destroy() {
  se_require SE_HOST_CLUSTER; se_require SE_HOST_LOCATION; se_require SE_STACK
  se_kubeconfig_dir="$(mktemp -d)"
  trap 'rm -rf "$se_kubeconfig_dir"' EXIT
  KUBECONFIG="$se_kubeconfig_dir/config"
  export KUBECONFIG
  se_credentials
  local owner
  owner="$(se_owner)"
  if [ -z "$owner" ]; then
    echo "$SE_CRD is already gone."
    return 0
  fi
  if [ "${owner#*/}" != "$SE_STACK" ]; then
    echo "$SE_CRD was not installed by this stack ($SE_LABEL_OWNER='${owner#*/}'); leaving it in place."
    return 0
  fi
  local shape
  shape="$(se_subresources)"
  if [ -n "$shape" ]; then
    echo "$SE_CRD carries this stack's label and is not this stack's CRD (it serves a subresource); leaving it in place."
    return 0
  fi
  # The namespaces are deleted without waiting, so their ServiceEntries can
  # outlive the modules' destroy by a little; wait for it before the CRD goes.
  local left="" attempt=0
  while [ "$attempt" -lt "$SE_DRAIN_ATTEMPTS" ]; do
    attempt=$((attempt + 1))
    left="$(kubectl get "$SE_CRD" --all-namespaces -o name)"
    [ -z "$left" ] && break
    sleep "$SE_DRAIN_INTERVAL_S"
  done
  if [ -n "$left" ]; then
    echo "WARNING: ServiceEntries remain on $SE_HOST_CLUSTER ($left); $SE_CRD left in place. The next plant clears it when they are this stack's own." >&2
    return 0
  fi
  kubectl delete crd "$SE_CRD" --ignore-not-found
}

case "${1:-}" in
  plant) se_plant ;;
  destroy) se_destroy ;;
  *) echo "usage: $0 plant|destroy" >&2; exit "$SE_EXIT_USAGE" ;;
esac
