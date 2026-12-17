#!/usr/bin/env bash
# Syncs the Helm chart's copies of operator-owned manifests from their source
# of truth under k8s-operator/config/:
#   - charts/kube-agents/crds/*.yaml are verbatim copies of config/crd/bases/.
#   - The RBAC rules in templates/operator-rbac.yaml are spliced from
#     config/rbac/role.yaml: the ClusterRole document between the GENERATED RULES
#     markers, the namespaced Role document between the GENERATED NAMESPACED RULES
#     markers.
#   - k8s-operator/config/profiles/role.yaml is the Role document of config/rbac/role.yaml,
#     copied whole for the profile namespace's kustomization (kustomize refuses a resource
#     above its own directory). The one destination under k8s-operator/config/.
#   - templates/agent-rbac-admission-policy.yaml is config/admission/agent-rbac-policy.yaml
#     wrapped in the chart's values gate. The chart is the only thing that installs those
#     policies, so a drifted copy is a backstop nobody applies.
#   - templates/a2a-gateway-pod-admission-policy.yaml is config/admission/a2a-gateway-pod-policy.yaml,
#     verbatim, wrapped in the kube-agents.a2aGatewayPodPolicyEnabled helper, which the operator's
#     A2A_GATEWAY_POD_POLICY env is set from too.
#   - templates/web-console-cr-admission-policy.yaml is config/admission/web-console-cr-policy.yaml,
#     verbatim, wrapped in the kube-agents.webConsoleCRPolicyEnabled helper.
#   - templates/agentschedule-provenance-admission-policy.yaml is config/admission/agentschedule-provenance-policy.yaml
#     under the admission values gate, with the chart's operator identity substituted.
#   - templates/agentschedule-builtin-admission-policy.yaml is config/admission/agentschedule-builtin-policy.yaml
#     under the admission values gate, with the chart's operator identity substituted for the
#     second of its operator usernames, as for the agent RBAC policy.
#   - templates/operator-rbac-admission-policy.yaml is config/admission/operator-rbac-policy.yaml,
#     likewise: the admission values gate on Kubernetes >= 1.30, and the chart's operator identity
#     for the second of its operator usernames.
#   - templates/a2a-dispatcher-job-admission-policy.yaml is config/admission/a2a-dispatcher-job-policy.yaml,
#     likewise, under kube-agents.a2aDispatcherJobPolicyEnabled and A2A_DISPATCHER_JOB_POLICY.
#   - templates/teambinding-admission-policy.yaml is config/admission/teambinding-policy.yaml
#     under the admission values gate, with the install's list of principals
#     (admissionPolicy.teamBindingPrincipals) in place of the source's empty list.
#   - templates/tier-permissions-admission-policy.yaml is config/admission/tier-permissions-policy.yaml
#     under the admission values gate, with no substitution.
#   - templates/unattended-writes-admission-policy.yaml is config/admission/unattended-writes-policy.yaml,
#     likewise.
#   - templates/unattended-writes-record-admission-policy.yaml is
#     config/admission/unattended-writes-record-policy.yaml under the admission values gate, with
#     the operator's ServiceAccount name in its chart form, as for the AgentSchedule builtin policy.
#   - templates/operator-webhooks.yaml is hand-maintained (the chart adds values gates and
#     the cert-manager objects), so it is compared rather than rewritten:
#     hack/check_chart_webhooks.py renders it and diffs the webhooks and Service
#     targetPort against config/webhook. Sync mode only prints a reminder.
# And one derived file whose source is NOT under config/:
#   - charts/kube-agents/files/footprint.yaml holds the resource totals of the pods the operator
#     renders, which the chart's quota preflight cannot compute for itself. It is summed
#     from the operator's settled golden manifest for the default example CR
#     (platformagent-settled.yaml, the render once the bus is provisioned, which carries the
#     hermes-bridge container, the provisioning Job and the A2A gateway), not from config/ and
#     not from a live render, so the goldens are what you edit: change the operator, re-bless
#     the goldens, then sync. Syncing before re-blessing regenerates the old numbers.
# Run with --check (CI, `make chart-check`) to fail instead of rewriting.
set -euo pipefail
cd "$(dirname "$0")/.."

CRD_SRC=k8s-operator/config/crd/bases
CRD_DST=charts/kube-agents/crds
ROLE_SRC=k8s-operator/config/rbac/role.yaml
RBAC_TPL=charts/kube-agents/templates/operator-rbac.yaml
readonly PROFILE_ROLE_DST=k8s-operator/config/profiles/role.yaml
VAP_SRC=k8s-operator/config/admission/agent-rbac-policy.yaml
VAP_TPL=charts/kube-agents/templates/agent-rbac-admission-policy.yaml
readonly GATEWAY_POD_VAP_SRC=k8s-operator/config/admission/a2a-gateway-pod-policy.yaml
readonly GATEWAY_POD_VAP_TPL=charts/kube-agents/templates/a2a-gateway-pod-admission-policy.yaml
readonly WEB_CONSOLE_CR_VAP_SRC=k8s-operator/config/admission/web-console-cr-policy.yaml
readonly WEB_CONSOLE_CR_VAP_TPL=charts/kube-agents/templates/web-console-cr-admission-policy.yaml
readonly DISPATCHER_JOB_VAP_SRC=k8s-operator/config/admission/a2a-dispatcher-job-policy.yaml
readonly DISPATCHER_JOB_VAP_TPL=charts/kube-agents/templates/a2a-dispatcher-job-admission-policy.yaml
readonly SCHEDULE_BUILTIN_VAP_SRC=k8s-operator/config/admission/agentschedule-builtin-policy.yaml
readonly SCHEDULE_BUILTIN_VAP_TPL=charts/kube-agents/templates/agentschedule-builtin-admission-policy.yaml
readonly OPERATOR_RBAC_VAP_SRC=k8s-operator/config/admission/operator-rbac-policy.yaml
readonly OPERATOR_RBAC_VAP_TPL=charts/kube-agents/templates/operator-rbac-admission-policy.yaml
readonly SCHEDULE_PROVENANCE_VAP_SRC=k8s-operator/config/admission/agentschedule-provenance-policy.yaml
readonly SCHEDULE_PROVENANCE_VAP_TPL=charts/kube-agents/templates/agentschedule-provenance-admission-policy.yaml
# The operator identity the provenance policy's source exempts (the kustomize path's), and the
# release's that the chart's copy exempts instead.
readonly SCHEDULE_PROVENANCE_OPERATOR_SRC="'system:serviceaccount:kubeagents-system:kubeagents-controller'"
readonly SCHEDULE_PROVENANCE_OPERATOR_TPL="'system:serviceaccount:{{ .Release.Namespace }}:{{ .Release.Name }}-operator-sa'"
readonly SCHEDULE_CREATOR_VAP_SRC=k8s-operator/config/admission/agentschedule-creator-policy.yaml
readonly SCHEDULE_CREATOR_VAP_TPL=charts/kube-agents/templates/agentschedule-creator-admission-policy.yaml
readonly SCHEDULE_CREATOR_VAP_FALLBACK=k8s-operator/config/admission/fallback/agentschedule-creator-policy-paramless.yaml
readonly TEAMBINDING_VAP_SRC=k8s-operator/config/admission/teambinding-policy.yaml
readonly TEAMBINDING_VAP_TPL=charts/kube-agents/templates/teambinding-admission-policy.yaml
readonly TIER_PERMISSIONS_VAP_SRC=k8s-operator/config/admission/tier-permissions-policy.yaml
readonly TIER_PERMISSIONS_VAP_TPL=charts/kube-agents/templates/tier-permissions-admission-policy.yaml
readonly UNATTENDED_WRITES_VAP_SRC=k8s-operator/config/admission/unattended-writes-policy.yaml
readonly UNATTENDED_WRITES_VAP_TPL=charts/kube-agents/templates/unattended-writes-admission-policy.yaml
readonly UNATTENDED_WRITES_RECORD_VAP_SRC=k8s-operator/config/admission/unattended-writes-record-policy.yaml
readonly UNATTENDED_WRITES_RECORD_VAP_TPL=charts/kube-agents/templates/unattended-writes-record-admission-policy.yaml
# The first line of the chart's copy: the admission values gate, on Kubernetes >= 1.30.
readonly TEAMBINDING_VAP_GATE='{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) }}'
# The line of the source that holds its empty list of principals, and the line the chart's copy
# has in its place: the install's list, as a JSON list of strings in a quoted YAML scalar.
readonly TEAMBINDING_PRINCIPALS_SRC='      expression: "[]"'
readonly TEAMBINDING_PRINCIPALS_TPL='      expression: {{ .Values.admissionPolicy.teamBindingPrincipals | default list | toJson | quote }}'
readonly WEBHOOK_SRC_DIR=k8s-operator/config/webhook
readonly WEBHOOK_TPL=charts/kube-agents/templates/operator-webhooks.yaml
readonly WEBHOOK_CHECK=hack/check_chart_webhooks.py
readonly FOOTPRINT_GEN=scripts/generate_chart_footprint.py
readonly FOOTPRINT_SRC=k8s-operator/internal/testing/testdata/platform/expected/platformagent-settled.yaml
readonly FOOTPRINT_DST=charts/kube-agents/files/footprint.yaml

check=false
[[ "${1:-}" == "--check" ]] && check=true

fail() {
  echo "ERROR: $1 (run 'make chart-sync' and commit the result)" >&2
  exit 1
}

# CRDs: verbatim copies, and no stale extras left behind in the chart.
for src in "$CRD_SRC"/*.yaml; do
  dst="$CRD_DST/$(basename "$src")"
  if $check; then
    [[ -f "$dst" ]] || fail "chart CRD copy missing: $dst"
    diff -u "$dst" "$src" >&2 || fail "chart CRD copy out of date: $dst"
  else
    cp "$src" "$dst"
  fi
done
for dst in "$CRD_DST"/*.yaml; do
  src="$CRD_SRC/$(basename "$dst")"
  if [[ ! -f "$src" ]]; then
    if $check; then
      fail "stale chart CRD with no source: $dst"
    else
      rm -f "$dst"
      echo "Removed stale chart CRD copy: $dst"
    fi
  fi
done

# RBAC rules: role.yaml carries two documents, the ClusterRole from the
# markers without `namespace=` and the Role from the ones with it (the write
# verbs on every kind the operator renders, bound in the install namespace and
# the profile namespace). Each document's rules block is spliced
# between its own pair of markers: GENERATED RULES for the ClusterRole,
# GENERATED NAMESPACED RULES for the Role. Without the BEGIN markers the awk
# pass would copy the template unchanged and both modes would silently pass
# with stale rules, so fail up front.
grep -q '# BEGIN GENERATED RULES' "$RBAC_TPL" ||
  fail "missing BEGIN GENERATED RULES marker in $RBAC_TPL"
grep -q '# BEGIN GENERATED NAMESPACED RULES' "$RBAC_TPL" ||
  fail "missing BEGIN GENERATED NAMESPACED RULES marker in $RBAC_TPL"
tmp=$(mktemp)
awk -v rolefile="$ROLE_SRC" '
  # splice(kind) prints the rules of the role.yaml document whose kind is
  # kind: lines after that document'"'"'s "rules:" up to the next "---".
  function splice(kind,    line, inkind, found, printed) {
    inkind = 0; found = 0; printed = 0
    while ((getline line < rolefile) > 0) {
      if (line == "---") { inkind = 0; found = 0; continue }
      if (line == "kind: " kind) { inkind = 1; continue }
      if (inkind && found) { print line; printed++ }
      if (inkind && line == "rules:") found = 1
    }
    close(rolefile)
    if (printed == 0) {
      print "ERROR: no rules found for kind " kind " in " rolefile > "/dev/stderr"
      exit 1
    }
  }
  /# BEGIN GENERATED NAMESPACED RULES/ { print; splice("Role"); skip = 1; next }
  /# BEGIN GENERATED RULES/ { print; splice("ClusterRole"); skip = 1; next }
  /# END GENERATED NAMESPACED RULES/ { skip = 0 }
  /# END GENERATED RULES/ { skip = 0 }
  !skip { print }
' "$RBAC_TPL" >"$tmp" || { rm -f "$tmp"; fail "splice failed — check $ROLE_SRC formatting"; }

# Sanity-check the splice: a missing END marker would truncate the template,
# and a reformatted role.yaml (e.g. "rules:" no longer at column 0) would
# splice zero rules into the ClusterRole.
grep -q '# END GENERATED RULES' "$tmp" || { rm -f "$tmp"; fail "splice lost the END marker in $RBAC_TPL"; }
grep -q '# END GENERATED NAMESPACED RULES' "$tmp" || { rm -f "$tmp"; fail "splice lost the END NAMESPACED marker in $RBAC_TPL"; }
grep -q '^  - apiGroups:' "$tmp" || { rm -f "$tmp"; fail "splice produced no rules — check $ROLE_SRC formatting"; }

if $check; then
  diff -u "$RBAC_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart ClusterRole rules out of date vs $ROLE_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$RBAC_TPL"
fi

# The profile namespace's copy of the Role document, for the kustomize path.
# config/profiles is its own kustomization (config/default's `namespace:`
# would rewrite the Role into the install namespace), and kustomize refuses a
# resource above its own directory, so the Role document is copied there
# whole, under a header, and held to role.yaml here the way the chart's
# spliced block is. The kustomization's namespace and prefix do the rest.
tmp=$(mktemp)
{
  echo "# GENERATED from $ROLE_SRC — do not edit by hand; run \`make chart-sync\`."
  echo "# The Role document of that file (the +kubebuilder:rbac markers with"
  echo "# \`namespace=\`), rendered into the profile namespace by this kustomization."
  # Records are the `---`-separated documents; the one whose kind line reads
  # `kind: Role` (and not `kind: ClusterRole`) is the namespaced document.
  awk 'BEGIN { RS = "---\n"; ORS = "" } /\nkind: Role\n/ { print "---\n" $0 }' "$ROLE_SRC"
} >"$tmp"
grep -q '^kind: Role$' "$tmp" || { rm -f "$tmp"; fail "no Role document found in $ROLE_SRC for $PROFILE_ROLE_DST"; }
if $check; then
  [[ -f "$PROFILE_ROLE_DST" ]] || { rm -f "$tmp"; fail "profile Role copy missing: $PROFILE_ROLE_DST"; }
  diff -u "$PROFILE_ROLE_DST" "$tmp" >&2 || { rm -f "$tmp"; fail "profile Role copy out of date vs $ROLE_SRC: $PROFILE_ROLE_DST"; }
  rm -f "$tmp"
else
  mv "$tmp" "$PROFILE_ROLE_DST"
fi

# Admission policies: the whole template is generated, so there is nothing in it
# to hand-edit and nothing to splice around — the chart adds only the values gate.
# Everything else, including the honesty header about what the policies do not
# cover, lives in the source file so every install that applies it carries it.
[[ -f "$VAP_SRC" ]] || fail "admission policy source missing: $VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) }}'
  echo "# GENERATED from $VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# See values.yaml (admissionPolicy) for the gate and when to turn it off.'
  echo '#'
  echo '# The semverCompare half is not the same switch as the values gate. ValidatingAdmissionPolicy'
  echo '# only reached v1 in Kubernetes 1.30, and Chart.yaml accepts >=1.29.0-0, so on a 1.29 cluster'
  echo '# a default install would fail the whole release (and, through Terraform, the whole apply) on'
  echo '# `no matches for kind`. Rendering nothing there is the only behaviour that keeps the chart'
  echo '# installable across the range it claims. It is a condition on this one template, not a'
  echo '# second delivery path.'
  # One substitution, and only this one: the chart runs the controller as
  # <release>-operator-sa in the release namespace, while the source file names
  # the kustomize path's kubeagents-controller. The policy's operator exemption
  # has to name the identity that will actually reconcile, so the chart's copy
  # gets the rendered form. tests/test_admission_policy_shipped.py applies the
  # same substitution before comparing the two, so a second one appearing here
  # fails that comparison rather than passing unnoticed.
  sed "s|'system:serviceaccount:kubeagents-system:kube-agents-operator-sa'|'system:serviceaccount:{{ .Release.Namespace }}:{{ .Release.Name }}-operator-sa'|" "$VAP_SRC"
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$VAP_TPL"
fi

# The AgentSchedule builtin policy: the agent RBAC policy's gate, and its one
# substitution, since it exempts the operator by name.
[[ -f "$SCHEDULE_BUILTIN_VAP_SRC" ]] || fail "admission policy source missing: $SCHEDULE_BUILTIN_VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) }}'
  echo "# GENERATED from $SCHEDULE_BUILTIN_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# See values.yaml (admissionPolicy) for the gate. The semverCompare half keeps a 1.29 cluster,'
  echo '# where ValidatingAdmissionPolicy is not v1 yet, installable.'
  sed "s|'system:serviceaccount:kubeagents-system:kube-agents-operator-sa'|'system:serviceaccount:{{ .Release.Namespace }}:{{ .Release.Name }}-operator-sa'|" "$SCHEDULE_BUILTIN_VAP_SRC"
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$SCHEDULE_BUILTIN_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $SCHEDULE_BUILTIN_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$SCHEDULE_BUILTIN_VAP_TPL"
fi

# The operator RBAC policy: the AgentSchedule builtin policy's gate and substitution, since it
# selects the operator by name.
[[ -f "$OPERATOR_RBAC_VAP_SRC" ]] || fail "admission policy source missing: $OPERATOR_RBAC_VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) }}'
  echo "# GENERATED from $OPERATOR_RBAC_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# See values.yaml (admissionPolicy) for the gate. The semverCompare half keeps a 1.29 cluster,'
  echo '# where ValidatingAdmissionPolicy is not v1 yet, installable; NOTES.txt says when it is skipped.'
  sed "s|'system:serviceaccount:kubeagents-system:kube-agents-operator-sa'|'system:serviceaccount:{{ .Release.Namespace }}:{{ .Release.Name }}-operator-sa'|" "$OPERATOR_RBAC_VAP_SRC"
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$OPERATOR_RBAC_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $OPERATOR_RBAC_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$OPERATOR_RBAC_VAP_TPL"
fi

# The tier permissions policy: the operator RBAC policy's gate, with no substitution.
[[ -f "$TIER_PERMISSIONS_VAP_SRC" ]] || fail "admission policy source missing: $TIER_PERMISSIONS_VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) }}'
  echo "# GENERATED from $TIER_PERMISSIONS_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# See values.yaml (admissionPolicy) for the gate. The semverCompare half keeps a 1.29 cluster,'
  echo '# where ValidatingAdmissionPolicy is not v1 yet, installable; NOTES.txt says when it is skipped.'
  cat "$TIER_PERMISSIONS_VAP_SRC"
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$TIER_PERMISSIONS_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $TIER_PERMISSIONS_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$TIER_PERMISSIONS_VAP_TPL"
fi

# The unattended writes policy: the tier permissions policy's gate, with no substitution.
[[ -f "$UNATTENDED_WRITES_VAP_SRC" ]] || fail "admission policy source missing: $UNATTENDED_WRITES_VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) }}'
  echo "# GENERATED from $UNATTENDED_WRITES_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# See values.yaml (admissionPolicy) for the gate. The semverCompare half keeps a 1.29 cluster,'
  echo '# where ValidatingAdmissionPolicy is not v1 yet, installable. Where it is skipped, the operator'
  echo '# uses no entry of spec.schedules.unattendedWrites.'
  cat "$UNATTENDED_WRITES_VAP_SRC"
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$UNATTENDED_WRITES_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $UNATTENDED_WRITES_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$UNATTENDED_WRITES_VAP_TPL"
fi

# The policy on the unattended writes record: the AgentSchedule builtin policy's gate, and its
# one substitution, since it leaves the operator out of its match by name.
[[ -f "$UNATTENDED_WRITES_RECORD_VAP_SRC" ]] || fail "admission policy source missing: $UNATTENDED_WRITES_RECORD_VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) }}'
  echo "# GENERATED from $UNATTENDED_WRITES_RECORD_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# See values.yaml (admissionPolicy) for the gate. The semverCompare half keeps a 1.29 cluster,'
  echo '# where ValidatingAdmissionPolicy is not v1 yet, installable. Where it is skipped, nothing'
  echo '# holds status.unattendedWrites to the operator but RBAC.'
  sed "s|'system:serviceaccount:kubeagents-system:kube-agents-operator-sa'|'system:serviceaccount:{{ .Release.Namespace }}:{{ .Release.Name }}-operator-sa'|" "$UNATTENDED_WRITES_RECORD_VAP_SRC"
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$UNATTENDED_WRITES_RECORD_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $UNATTENDED_WRITES_RECORD_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$UNATTENDED_WRITES_RECORD_VAP_TPL"
fi

# The AgentSchedule provenance policy: the agent RBAC policy's gate, and one substitution: the
# release's operator in place of the kustomize path's, the identity it lets create a migrated
# schedule.
[[ -f "$SCHEDULE_PROVENANCE_VAP_SRC" ]] || fail "admission policy source missing: $SCHEDULE_PROVENANCE_VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) }}'
  echo "# GENERATED from $SCHEDULE_PROVENANCE_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# See values.yaml (admissionPolicy) for the gate. The semverCompare half keeps a 1.29 cluster,'
  echo '# where ValidatingAdmissionPolicy is not v1 yet, installable.'
  # Exactly one replacement, or fail: a reworded source must not leave the chart exempting the
  # kustomize path's operator, which the release's operator isn't.
  awk -v from="$SCHEDULE_PROVENANCE_OPERATOR_SRC" -v to="$SCHEDULE_PROVENANCE_OPERATOR_TPL" '
    { n = index($0, from); if (n) { $0 = substr($0, 1, n - 1) to substr($0, n + length(from)); replaced++ } print }
    END { if (replaced != 1) exit 1 }
  ' "$SCHEDULE_PROVENANCE_VAP_SRC" || { rm -f "$tmp"; fail "the operator identity is not on exactly one line of $SCHEDULE_PROVENANCE_VAP_SRC"; }
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$SCHEDULE_PROVENANCE_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $SCHEDULE_PROVENANCE_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$SCHEDULE_PROVENANCE_VAP_TPL"
fi

# The AgentSchedule creator policy: under its helper, because the operator Deployment's
# A2A_AGENTSCHEDULE_CREATOR_POLICY is rendered from that helper too, and with one substitution:
# the release's operator in place of the kustomize path's, the one identity it exempts. Its param
# shape (ScheduleRunners, #9233) renders only while the API server serves that kind; otherwise the
# paramless fallback, policy and binding together, since either one naming an unserved param kind
# fails to configure and refuses every AgentSchedule write.
[[ -f "$SCHEDULE_CREATOR_VAP_SRC" ]] || fail "admission policy source missing: $SCHEDULE_CREATOR_VAP_SRC"
[[ -f "$SCHEDULE_CREATOR_VAP_FALLBACK" ]] || fail "admission policy fallback missing: $SCHEDULE_CREATOR_VAP_FALLBACK"
operator_sub="s|'system:serviceaccount:kubeagents-system:kubeagents-controller'|'system:serviceaccount:{{ .Release.Namespace }}:{{ .Release.Name }}-operator-sa'|"
tmp=$(mktemp)
{
  echo '{{- if include "kube-agents.agentScheduleCreatorPolicyEnabled" . }}'
  echo "# GENERATED from $SCHEDULE_CREATOR_VAP_SRC and $SCHEDULE_CREATOR_VAP_FALLBACK — do not edit by hand; run \`make chart-sync\`."
  echo '# Rendered where kube-agents.agentScheduleCreatorPolicyEnabled (_helpers.tpl) holds: the'
  echo '# admissionPolicy values gate, on Kubernetes >= 1.30. The operator'"'"'s A2A_AGENTSCHEDULE_CREATOR_POLICY'
  echo '# is set from the same helper. The ScheduleRunners param shape renders only where the API server'
  echo '# serves that kind (its CRD applied; Helm never upgrades crds/), else the paramless fallback.'
  echo '{{- if .Capabilities.APIVersions.Has "kubeagents.x-k8s.io/v1alpha1/ScheduleRunners" }}'
  sed "$operator_sub" "$SCHEDULE_CREATOR_VAP_SRC"
  echo '{{- else }}'
  sed "$operator_sub" "$SCHEDULE_CREATOR_VAP_FALLBACK"
  echo '{{- end }}'
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$SCHEDULE_CREATOR_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $SCHEDULE_CREATOR_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$SCHEDULE_CREATOR_VAP_TPL"
fi

# The TeamBinding policy: the admission values gate, and one substitution of a whole line: the
# install's list of principals (admissionPolicy.teamBindingPrincipals) in place of the source's
# empty list. The awk pass fails unless it replaces exactly one line, so a reworded source can't
# leave the chart with a list that no value reaches.
[[ -f "$TEAMBINDING_VAP_SRC" ]] || fail "admission policy source missing: $TEAMBINDING_VAP_SRC"
body=$(mktemp)
awk -v src="$TEAMBINDING_PRINCIPALS_SRC" -v tpl="$TEAMBINDING_PRINCIPALS_TPL" '
  $0 == src { print tpl; replaced++; next }
  { print }
  END { if (replaced != 1) exit 1 }
' "$TEAMBINDING_VAP_SRC" >"$body" || {
  rm -f "$body"
  echo "ERROR: the empty list of principals is not on exactly one line of $TEAMBINDING_VAP_SRC." >&2
  echo "       Keep that line as TEAMBINDING_PRINCIPALS_SRC in $0 has it, or change both." >&2
  exit 1
}
tmp=$(mktemp)
{
  echo "$TEAMBINDING_VAP_GATE"
  echo "# GENERATED from $TEAMBINDING_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# See values.yaml (admissionPolicy) for the gate and for the list of principals. The'
  echo '# semverCompare half keeps a 1.29 cluster, where ValidatingAdmissionPolicy is not v1 yet,'
  echo '# installable.'
  cat "$body"
  echo '{{- end }}'
} >"$tmp"
rm -f "$body"

if $check; then
  diff -u "$TEAMBINDING_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $TEAMBINDING_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$TEAMBINDING_VAP_TPL"
fi

# The gateway's pod policy: the same shape, under the helper rather than an inline gate,
# because the operator Deployment's A2A_GATEWAY_POD_POLICY is rendered from that helper
# too, and one condition in one place is what keeps the two from disagreeing. Verbatim:
# the policy names no release-scoped identity, so there is nothing to substitute.
[[ -f "$GATEWAY_POD_VAP_SRC" ]] || fail "admission policy source missing: $GATEWAY_POD_VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if include "kube-agents.a2aGatewayPodPolicyEnabled" . }}'
  echo "# GENERATED from $GATEWAY_POD_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# Rendered where kube-agents.a2aGatewayPodPolicyEnabled (_helpers.tpl) holds: the'
  echo '# admissionPolicy values gate, on Kubernetes >= 1.30. The operator'"'"'s A2A_GATEWAY_POD_POLICY'
  echo '# is set from the same helper.'
  cat "$GATEWAY_POD_VAP_SRC"
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$GATEWAY_POD_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $GATEWAY_POD_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$GATEWAY_POD_VAP_TPL"
fi

# The web console's PlatformAgent policy: the same shape, under its own helper, which
# also holds it to the installs where the console's ServiceAccount and its Role on the
# CR render. Verbatim: the policy selects the console by its name's suffix, so there is
# nothing release-scoped to substitute.
[[ -f "$WEB_CONSOLE_CR_VAP_SRC" ]] || fail "admission policy source missing: $WEB_CONSOLE_CR_VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if include "kube-agents.webConsoleCRPolicyEnabled" . }}'
  echo "# GENERATED from $WEB_CONSOLE_CR_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# Rendered where kube-agents.webConsoleCRPolicyEnabled (_helpers.tpl) holds: the'
  echo '# admissionPolicy values gate, on Kubernetes >= 1.30, with the web console and its'
  echo '# environment page on.'
  cat "$WEB_CONSOLE_CR_VAP_SRC"
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$WEB_CONSOLE_CR_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $WEB_CONSOLE_CR_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$WEB_CONSOLE_CR_VAP_TPL"
fi

# The dispatcher's Job policy: the gateway's shape, under its own helper, which the
# operator's A2A_DISPATCHER_JOB_POLICY is rendered from (the operator runs Job mode only
# under it).
[[ -f "$DISPATCHER_JOB_VAP_SRC" ]] || fail "admission policy source missing: $DISPATCHER_JOB_VAP_SRC"
tmp=$(mktemp)
{
  echo '{{- if include "kube-agents.a2aDispatcherJobPolicyEnabled" . }}'
  echo "# GENERATED from $DISPATCHER_JOB_VAP_SRC — do not edit by hand; run \`make chart-sync\`."
  echo '# Rendered where kube-agents.a2aDispatcherJobPolicyEnabled (_helpers.tpl) holds: the'
  echo '# admissionPolicy values gate, on Kubernetes >= 1.30. The operator'"'"'s A2A_DISPATCHER_JOB_POLICY'
  echo '# is set from the same helper.'
  cat "$DISPATCHER_JOB_VAP_SRC"
  echo '{{- end }}'
} >"$tmp"

if $check; then
  diff -u "$DISPATCHER_JOB_VAP_TPL" "$tmp" >&2 || { rm -f "$tmp"; fail "chart admission policy out of date vs $DISPATCHER_JOB_VAP_SRC"; }
  rm -f "$tmp"
else
  mv "$tmp" "$DISPATCHER_JOB_VAP_TPL"
fi

# Webhooks: compared, not generated. The failure message is deliberately not fail(),
# because `make chart-sync` does not touch this template; the fix is a hand edit.
# The script exits 1 on drift and 2 when it could not run (no helm, no PyYAML,
# a failed render); only the first gets the hand-edit hint, the second has
# already said what to install.
if $check; then
  webhook_rc=0
  python3 "$WEBHOOK_CHECK" || webhook_rc=$?
  if [[ $webhook_rc -eq 1 ]]; then
    echo "ERROR: $WEBHOOK_TPL has drifted from $WEBHOOK_SRC_DIR (see the diff above)." >&2
    echo "       It is hand-maintained: edit the template to match the source, then rerun 'make chart-check'." >&2
    exit 1
  elif [[ $webhook_rc -ne 0 ]]; then
    exit "$webhook_rc"
  fi
  # Footprint: the same exit-code split as the webhook check above. 1 is drift, and
  # anything else is "could not run" (no PyYAML, an unreadable golden), which must not
  # be reported as drift because the fix is a different one.
  footprint_rc=0
  python3 "$FOOTPRINT_GEN" --check || footprint_rc=$?
  if [[ $footprint_rc -eq 1 ]]; then
    echo "ERROR: $FOOTPRINT_DST has drifted from $FOOTPRINT_SRC (see the diff above)." >&2
    echo "       Both are goldens, so re-bless them before syncing:" >&2
    echo "       (cd k8s-operator && go test ./internal/testing/... -update), then 'make chart-sync'." >&2
    echo "       That package, not ./internal/controller/..., writes this golden; the latter has an" >&2
    echo "       unrelated -update flag of its own that exits 0 and leaves this golden stale." >&2
    exit 1
  elif [[ $footprint_rc -ne 0 ]]; then
    exit "$footprint_rc"
  fi
  echo "Chart CRD, RBAC and admission-policy copies are in sync with k8s-operator/config, the webhook template matches $WEBHOOK_SRC_DIR, and $FOOTPRINT_DST matches $FOOTPRINT_SRC."
else
  echo "Chart CRD, RBAC and admission-policy copies synced from k8s-operator/config."
  echo "Note: $WEBHOOK_TPL is hand-maintained and was not rewritten; 'make chart-check' compares it with $WEBHOOK_SRC_DIR."
  python3 "$FOOTPRINT_GEN"
fi
