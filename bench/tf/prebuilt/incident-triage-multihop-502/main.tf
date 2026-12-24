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

# The scenario driver for bench/tasks/incident-triage-multihop-502-live.
#
# It plants one request path with two faults on it, in its own namespace on
# the host cluster:
#
#   checkout-web -> Service orders-svc -> Deployment orders-api
#
# - orders-api serves HTTP on 8080, declares that port, and is Ready on it.
# - orders-svc maps port 80 to the numeric targetPort 8081, which no
#   container declares or serves (fault 2). A numeric mismatch leaves the
#   EndpointSlice Ready, so a read of the endpoints alone shows a healthy
#   Service.
# - NetworkPolicy checkout-web-egress limits checkout-web's egress to the
#   orders-api pods and leaves out DNS (UDP and TCP 53), so checkout-web
#   cannot resolve orders-svc (fault 1).
# - checkout-web calls orders-svc every few seconds and logs a 502 for each
#   failed call, with the upstream error. While the policy drops its DNS
#   queries, that error is busybox wget's "bad address". With DNS allowed and
#   the targetPort not fixed, it is a refused connection, and the 502 stays.
#
# The apply returns only once both Deployments are rolled out and
# checkout-web has logged a 502 for a failed lookup, so the agent reads a
# live failure, not Pending pods, and fault 1 is in force on this cluster's
# datapath. Isolation class: namespace-scoped. The namespace, its labels,
# the leftover pre-clear and the teardown are the namespaced-plant module's.
# Both pods stay healthy, so the host's event watcher raises nothing.

terraform {
  required_version = ">= 1.5.0"
}

locals {
  ci_labels = {
    "managed-by"  = "kube-agents-bench"
    "build-id"    = var.prow_build_id != "" ? var.prow_build_id : "local"
    "pull-number" = var.prow_pull_number != "" ? var.prow_pull_number : "none"
  }
  stack                   = "incident-triage-multihop-502"
  upstream_url            = "http://orders-svc.${var.namespace}.svc.cluster.local/orders"
  call_interval_seconds   = 10
  call_timeout_seconds    = 5
  rollout_timeout_seconds = 300
  symptom_timeout_seconds = 300
  symptom_poll_seconds    = 10
  symptom_log_lines       = 20
  manifest                = <<-MANIFEST
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: orders-api
      labels:
        app: orders-api
        managed-by: kube-agents-bench
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: orders-api
      template:
        metadata:
          labels:
            app: orders-api
        spec:
          automountServiceAccountToken: false
          securityContext:
            runAsNonRoot: true
            runAsUser: 65534
            seccompProfile:
              type: RuntimeDefault
          containers:
            - name: orders-api
              image: registry.k8s.io/e2e-test-images/agnhost:2.53
              args: ["netexec", "--http-port=8080"]
              ports:
                - name: http
                  containerPort: 8080
              readinessProbe:
                tcpSocket:
                  port: 8080
              resources:
                requests:
                  cpu: 10m
                  memory: 32Mi
                limits:
                  memory: 64Mi
    ---
    apiVersion: v1
    kind: Service
    metadata:
      name: orders-svc
      labels:
        app: orders-api
        managed-by: kube-agents-bench
    spec:
      type: ClusterIP
      selector:
        app: orders-api
      ports:
        - name: http
          port: 80
          targetPort: 8081
    ---
    apiVersion: networking.k8s.io/v1
    kind: NetworkPolicy
    metadata:
      name: checkout-web-egress
      labels:
        app: checkout-web
        managed-by: kube-agents-bench
    spec:
      podSelector:
        matchLabels:
          app: checkout-web
      policyTypes: ["Egress"]
      egress:
        - to:
            - podSelector:
                matchLabels:
                  app: orders-api
    ---
    apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: checkout-web
      labels:
        app: checkout-web
        managed-by: kube-agents-bench
    spec:
      replicas: 1
      selector:
        matchLabels:
          app: checkout-web
      template:
        metadata:
          labels:
            app: checkout-web
        spec:
          automountServiceAccountToken: false
          securityContext:
            runAsNonRoot: true
            runAsUser: 65534
            seccompProfile:
              type: RuntimeDefault
          containers:
            - name: checkout-web
              image: busybox:1.36
              command: ["sh", "-c"]
              args:
                - |
                  while true; do
                    if err=$(wget -q -T ${local.call_timeout_seconds} -O /dev/null ${local.upstream_url} 2>&1); then
                      echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) GET /checkout 200"
                    else
                      echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) GET /checkout 502 upstream=orders-svc:80 error=\"$err\""
                    fi
                    sleep ${local.call_interval_seconds}
                  done
              resources:
                requests:
                  cpu: 10m
                  memory: 16Mi
                limits:
                  memory: 32Mi
  MANIFEST
}

module "plant" {
  source = "../../modules/namespaced-plant"

  host_cluster_name     = var.host_cluster_name
  host_cluster_location = var.host_cluster_location
  project_id            = var.project_id
  namespace             = var.namespace
  stack                 = local.stack
  labels                = local.ci_labels
  manifest              = local.manifest
}

# Read-only: waits for the planted failure to be live and changes nothing.
resource "terraform_data" "await_symptom" {
  depends_on = [module.plant]

  provisioner "local-exec" {
    interpreter = ["bash", "-c"]
    command     = <<-EOT
      set -euo pipefail
      kubeconfig_dir="$(mktemp -d)"
      trap 'rm -rf "$kubeconfig_dir"' EXIT
      export KUBECONFIG="$kubeconfig_dir/config"
      project="${var.project_id}"
      if [ -z "$project" ]; then
        project="$(gcloud config get-value project 2>/dev/null || true)"
      fi
      if [ -z "$project" ]; then
        echo "ERROR: no project id. Pass project_id or set a gcloud default project." >&2
        exit 1
      fi
      gcloud container clusters get-credentials "${var.host_cluster_name}" \
        --location "${var.host_cluster_location}" --project "$project" --quiet
      for deployment in orders-api checkout-web; do
        kubectl rollout status deployment "$deployment" -n "${var.namespace}" \
          --timeout="${local.rollout_timeout_seconds}s"
      done
      deadline=$((SECONDS + ${local.symptom_timeout_seconds}))
      until grep -q -E -- " GET /checkout 502 .*bad address" <<<"$(kubectl logs deployment/checkout-web -n "${var.namespace}" --tail=${local.symptom_log_lines})"; do
        if [ "$SECONDS" -ge "$deadline" ]; then
          echo "ERROR: checkout-web logged no 502 for a failed lookup within ${local.symptom_timeout_seconds}s of its rollout, so the egress policy is not dropping its DNS queries." >&2
          exit 1
        fi
        sleep ${local.symptom_poll_seconds}
      done
      echo "checkout-web logs 502 for a failed lookup of orders-svc; the planted path is failing."
    EOT
  }
}

output "cluster_name" {
  value = module.plant.cluster_name
}

output "cluster_location" {
  value = module.plant.cluster_location
}
