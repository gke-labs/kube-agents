/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"

	authorizationv1 "k8s.io/api/authorization/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	authorizationv1client "k8s.io/client-go/kubernetes/typed/authorization/v1"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The operator's image and its ClusterRole ship together only when whoever
// deploys it re-applies both. A `make deploy` from a floating tag, or a
// `kubectl set image`, moves the image on the next pod reschedule and leaves
// the role where it was, and the first verb the newer controller needs that
// the older role lacks becomes an unbounded `Reconciler error` loop that
// reads like an RBAC misconfiguration (#1009). Nothing in that loop says the
// role is simply older than the binary.
//
// So the controller asks the API server, once at startup and again every
// rbacReprobeInterval, whether it holds every permission its own RBAC markers
// declare, and reports the ones it does not: one log line at boot, and a
// Degraded condition on every PlatformAgent it reconciles. It does not stop
// reconciling — a verb used only on an optional path (tokenreviews for the
// split broker, fqdnnetworkpolicies) must not take a working install down,
// and a bail-out withholds guardrails (#964). Steps that hit a forbidden error
// still fail exactly as before; the difference is that the status now names
// the cause.
//
// The probe does not run on the reconcile worker, with one exception. It is one
// SelfSubjectAccessReview per (verb, resource) — one per tuple in requiredPermissions below — and the
// PlatformAgent controller has a single worker, so a reconcile that paid for
// the round trips would stall every agent for their duration. The checker is
// a manager Runnable that re-probes on its own ticker under a deadline;
// Reconcile only reads the last answer. The exception is Observe: the first
// reconcile of an agent in a namespace the checker has not seen probes once,
// inline, so that reconcile can write the agent's status (see Observe).
//
// SelfSubjectAccessReview needs no grant of its own: every authenticated
// subject may create one through the bootstrap system:basic-user ClusterRole,
// so role.yaml gains nothing for this probe.
const (
	// reasonRBACIncomplete is the Degraded condition reason while any required
	// permission is denied.
	reasonRBACIncomplete = "RBACIncomplete"
	// degradedConditionType is the condition updateStatusReady already owns;
	// the RBAC self-check shares it rather than inventing a fourth type.
	degradedConditionType = "Degraded"
	// rbacReprobeInterval is the checker's own tick, and the requeue a reconcile
	// asks for while a denial stands, so a re-applied ClusterRole clears the
	// condition without an operator restart or an unrelated event.
	rbacReprobeInterval = 5 * time.Minute
	// RBACProbeTimeout bounds one probe. The boot probe runs before the manager
	// and its health endpoints start, so an API server that accepts the
	// connection and never answers must not hold the pod there past its
	// liveness probe; the ticker probe must not pile up behind a slow one.
	RBACProbeTimeout = 30 * time.Second
	// rbacProbeConcurrency caps the reviews in flight at once. The calls are
	// independent and evaluated locally by the API server's authorizer, so
	// they parallelise well; the cap keeps a probe from opening every one of
	// them at once against a struggling API server.
	rbacProbeConcurrency = 16
	// RBACIncompleteCause is the sentence the boot log line and the condition
	// both carry: what happened and the two ways to fix it. Exported for main.go.
	RBACIncompleteCause = "the ClusterRole or namespaced Role bound to the operator is older than this image; " +
		"re-apply k8s-operator/config (make deploy) or run helm upgrade so RBAC and image ship together"
	// rbacAgentNamespaceCause follows RBACIncompleteCause on a condition whose
	// denials include a PlatformAgent's own namespace or its profile namespace:
	// that one is not skew but a missing Role and RoleBinding. Both install
	// paths render them in the install namespace and its profile namespace, so
	// the fix there is the upgrade, not a hand-made Role: Helm refuses to adopt
	// one on the next upgrade, so a hand-made copy goes first. A namespace
	// neither path renders into (an agent created elsewhere; a profile
	// namespace made by hand under a chart with platformAgent.enabled false)
	// gets them by hand. A RoleBinding can name a Role in its own namespace
	// only, so the Role is copied, not referenced.
	rbacAgentNamespaceCause = "a denial marked (in namespace ...) means that namespace has no copy of the " +
		"operator's namespaced Role and no RoleBinding to it; for the install namespace's profile namespace " +
		"(<install namespace>-profiles), which the chart and make deploy render into, delete any hand-made copy " +
		"and run helm upgrade or make deploy; a namespace neither path renders into (an agent's namespace " +
		"elsewhere, or a profile namespace made by hand with platformAgent.enabled false) gets both by hand"
	// rbacAgentNamespaceLabelMark is the substring of a denied label that names
	// an agent namespace (rbacAgentNamespaceLabelFormat's opening), which
	// rbacIncompleteMessage looks for to add rbacAgentNamespaceCause.
	rbacAgentNamespaceLabelMark = " (in namespace "
	// rbacIncompleteMessagePrefix opens the condition message; the denied
	// permissions follow it.
	rbacIncompleteMessagePrefix = "The operator is denied permissions its RBAC markers declare: "
	// rbacProbeLogName is the logger name for lines the checker writes outside
	// a reconcile.
	rbacProbeLogName = "rbac-selfcheck"
	// rbacSubresourceSeparator splits "pods/log" into resource and subresource.
	rbacSubresourceSeparator = "/"
	// rbacNamespacedLabelSuffix marks a namespaced permission in the denied
	// list, so a shortfall reads "create secrets (in the operator's namespace)"
	// and nobody goes looking for a missing ClusterRole rule.
	rbacNamespacedLabelSuffix = " (in the operator's namespace)"
	// rbacAgentNamespaceLabelFormat is the same mark for a PlatformAgent's own
	// namespace, when that is not the operator's, and for its profile namespace:
	// "create secrets (in namespace team-a)", "create deployments.apps (in
	// namespace kubeagents-system-profiles)". The namespaced Role is bound in
	// the install namespace and the profile namespace by both install paths
	// (the chart and make deploy alike, in every mode); those two
	// namespaces, and an agent elsewhere, are what the operator-namespace
	// probe cannot see.
	rbacAgentNamespaceLabelFormat = " (in namespace %s)"
)

// requiredPermission is one rule the controller needs, in the shape the
// +kubebuilder:rbac markers in this package declare it.
type requiredPermission struct {
	Group     string
	Resources []string
	Verbs     []string

	// Name scopes the probe to one object, matching a marker that carries
	// resourceNames. It is not optional decoration: a grant scoped by
	// resourceNames does NOT authorize the unscoped request, so probing
	// without the name asks for strictly more than the marker declares and
	// the check reports a shortfall that does not exist. Found live — the
	// operator reported RBACIncomplete against a ClusterRole that had
	// exactly the rule it was asking about.
	Name string

	// Namespaced marks a rule the markers declare with `namespace=`, which
	// controller-gen renders as a Role in the install namespace rather than
	// into the ClusterRole. The probe asks about that namespace: a grant held
	// through a RoleBinding does not authorize the cluster-wide request, so
	// probing without it would report a shortfall on every correctly
	// installed operator.
	Namespaced bool
}

var (
	rbacReadVerbs  = []string{"get", "list", "watch"}
	rbacWriteVerbs = []string{"get", "list", "watch", "create", "update", "patch", "delete"}
	// rbacNamespacedWriteVerbs is the namespaced half of every rendered kind's
	// grant: the verbs that change an object, without the reads the
	// ClusterRole holds for the informers and for escalation prevention.
	rbacNamespacedWriteVerbs = []string{"create", "update", "patch", "delete"}
	// rbacSecretsListLabel and rbacSecretsWatchLabel are the denied labels of
	// the cluster-wide Secret enumeration tuples. resolveMinimalRoleSecretsRead
	// looks for them in Denied() to tell an operator whose ClusterRole predates
	// the grant, so the agent's minimal role is not widened under it. They are
	// built by the same function that labels the probe, so the two cannot
	// drift apart in spelling; the test named above pins the scope.
	rbacSecretsListLabel  = describePermission("list", "", "secrets")
	rbacSecretsWatchLabel = describePermission("watch", "", "secrets")
)

// requiredPermissions mirrors the +kubebuilder:rbac markers in this package,
// which controller-gen turns into config/rbac/role.yaml. The markers are
// comments and role.yaml is not in the binary, so this is a second copy by
// necessity; TestRequiredPermissionsMatchTheGeneratedRole parses role.yaml and
// fails on any difference in either direction, so a marker change that forgets
// this list does not build green.
// agentScheduleWriteVerbs are the built-in schedule renderer's writes on
// agentschedules.
var agentScheduleWriteVerbs = rbacNamespacedWriteVerbs

var requiredPermissions = []requiredPermission{
	// The custom resources, each verb with a caller (the markers above
	// Reconcile and tests/test_operator_secrets_grant.py name them): no
	// create or delete on platformagents, no whole-status update on
	// agentplugins. list and watch on platformagents/status are escalation
	// prevention for the agent's local Role, which grants them.
	{Group: "kubeagents.x-k8s.io", Resources: []string{"platformagents"}, Verbs: []string{"get", "list", "watch", "update", "patch"}},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"platformagents/status"}, Verbs: []string{"get", "list", "watch", "update", "patch"}},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"platformagents/finalizers"}, Verbs: []string{"update"}},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"agentplugins"}, Verbs: rbacReadVerbs},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"agentplugins/status"}, Verbs: []string{"get", "patch"}},
	// agentprofiles: the AgentProfile reconciler adds and removes its
	// finalizer with a merge patch (patchFinalizers; no update, which would
	// drop spec fields a newer CRD added) and writes status with
	// Status().Update; the PlatformAgent reconciler lists them into the
	// identity map.
	// No agentprofiles/finalizers: nothing carries an owner reference to a
	// profile, so owner-references admission never asks for it.
	{Group: "kubeagents.x-k8s.io", Resources: []string{"agentprofiles"}, Verbs: []string{"get", "list", "watch", "patch"}},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"agentprofiles/status"}, Verbs: []string{"get", "update"}},
	// tiers: the Tier reconciler reads each tier and writes its Accepted
	// condition (#3659). Nothing else: tiers are cluster administrators' to
	// write.
	{Group: "kubeagents.x-k8s.io", Resources: []string{"tiers"}, Verbs: rbacReadVerbs},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"tiers/status"}, Verbs: []string{"get", "update", "patch"}},
	// agentschedules: the AgentSchedule reconciler reads each schedule and
	// writes its run state (gke-labs/kube-agents#5617), and the PlatformAgent
	// reconciler renders the built-in schedules: create, rewrite, delete
	// (platformagent_builtin_schedules.go). Only the operator and, later, the
	// broker write schedules: no agent ServiceAccount does.
	{Group: "kubeagents.x-k8s.io", Resources: []string{"agentschedules"}, Verbs: rbacReadVerbs},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"agentschedules"}, Verbs: agentScheduleWriteVerbs, Namespaced: true},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"agentschedules/status"}, Verbs: []string{"get", "update"}},
	// schedulerunners: the PlatformAgent reconciler writes each namespace's
	// list of gateways the creator policy lets run a schedule now, and the
	// AgentSchedule reconciler reads it (schedule_runners.go, #9233). The
	// operator alone writes the kind: no aggregated role grants it.
	{Group: "kubeagents.x-k8s.io", Resources: []string{"schedulerunners"}, Verbs: rbacReadVerbs},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"schedulerunners"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	// Every rendered kind is two tuples: the reads cluster-wide, for the
	// informers and for escalation prevention, and the writes namespaced, in
	// the Role document (the markers carry `namespace=`), which both install
	// paths bind in the install namespace and the chart binds in the profile
	// namespace as well. docs/designs/operator-namespaced-write-verbs.md.
	{Group: "apps", Resources: []string{"deployments", "statefulsets"}, Verbs: rbacReadVerbs},
	{Group: "apps", Resources: []string{"deployments", "statefulsets"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	{Group: "apps", Resources: []string{"daemonsets", "replicasets"}, Verbs: rbacReadVerbs},
	// The bus StatefulSet's revisions: which profiles every server has
	// loaded (a2aRevisionLoadedProfiles).
	{Group: "apps", Resources: []string{"controllerrevisions"}, Verbs: []string{"get"}},
	{Group: "", Resources: []string{"serviceaccounts", "persistentvolumeclaims", "configmaps", "services", "pods"}, Verbs: rbacReadVerbs},
	{Group: "", Resources: []string{"serviceaccounts", "persistentvolumeclaims", "configmaps", "services", "pods"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	{Group: "", Resources: []string{"namespaces", "nodes", "persistentvolumes", "limitranges", "endpoints", "pods/log"}, Verbs: rbacReadVerbs},
	// pods/eviction create: restartProxyProfileMapStraggler evicts a proxy
	// replica still on an older profile map, so the proxy's
	// PodDisruptionBudget applies. Namespaced, like the other pod writes.
	{Group: "", Resources: []string{"pods/eviction"}, Verbs: []string{"create"}, Namespaced: true},
	// events: read with the rest, plus create and patch for the Recorder's
	// Events on the PlatformAgent, in its namespace. On an install whose
	// RBAC predates the recorder this is the shortfall the self-check names.
	{Group: "", Resources: []string{"events"}, Verbs: rbacReadVerbs},
	{Group: "", Resources: []string{"events"}, Verbs: []string{"create", "patch"}, Namespaced: true},
	// resourcequotas: the mode-next session-pod bound and the profile quota
	// are rendered and removed by the operator, so this one has writes.
	{Group: "", Resources: []string{"resourcequotas"}, Verbs: rbacReadVerbs},
	{Group: "", Resources: []string{"resourcequotas"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	// secrets, read, cluster-wide: `get` for checkShellSandboxKeys and
	// stampSecretEnvHash, by name; `list` and `watch` held only so
	// the agent's audit ClusterRole, which carries them when
	// resolveMinimalRoleSecretsRead allows, passes escalation prevention. resolveMinimalRoleSecretsRead
	// reads the list and watch denials out of Denied() by their labels
	// (rbacSecretsListLabel, rbacSecretsWatchLabel), so this tuple stays
	// cluster-scoped: a namespaced one is labelled with a suffix the match
	// would miss. TestTheMinimalRoleSecretsReadLabelsAreTheProbesOwn pins it.
	{Group: "", Resources: []string{"secrets"}, Verbs: rbacReadVerbs},
	// secrets, write, namespaced: the mode-next A2A credential and config
	// Secrets and the kube-proxy TLS Secret the operator generates. The marker
	// carries `namespace=`, so the grant is a Role in the install namespace and
	// the ClusterRole carries no Secret write verb. See
	// tests/test_operator_secrets_grant.py.
	{Group: "", Resources: []string{"secrets"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	{Group: "metrics.k8s.io", Resources: []string{"nodes", "pods"}, Verbs: rbacReadVerbs},
	{Group: "autoscaling", Resources: []string{"horizontalpodautoscalers"}, Verbs: rbacReadVerbs},
	{Group: "batch", Resources: []string{"cronjobs"}, Verbs: rbacReadVerbs},
	// jobs: the mode-next provisioning run is created and swept by the operator.
	{Group: "batch", Resources: []string{"jobs"}, Verbs: rbacReadVerbs},
	{Group: "batch", Resources: []string{"jobs"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	// dispatchjobtemplates: the dispatcher Job admission policy's params in
	// the profile namespace, which the operator alone writes. The reads stay
	// cluster-wide (no watch; the teardown lists the kind in the profile
	// namespace without checking that the Role is bound there), the writes
	// are namespaced. podtemplates: create only, the dry run that
	// defaults them.
	{Group: "kubeagents.x-k8s.io", Resources: []string{"dispatchjobtemplates"}, Verbs: []string{"get", "list"}},
	{Group: "kubeagents.x-k8s.io", Resources: []string{"dispatchjobtemplates"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	{Group: "", Resources: []string{"podtemplates"}, Verbs: []string{"create"}, Namespaced: true},
	// The dispatcher Job admission policy and its binding, read by name
	// before the dispatcher gets its Jobs Role (dispatcherJobPolicyInPlace).
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicies"}, Verbs: []string{"get"}, Name: dispatcherJobPolicyName},
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicybindings"}, Verbs: []string{"get"}, Name: dispatcherJobPolicyName},
	// The AgentSchedule creator admission policy and its binding, read by
	// name before a user schedule is admitted (creatorPolicyInPlace).
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicies"}, Verbs: []string{"get"}, Name: agentScheduleCreatorPolicyName},
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicybindings"}, Verbs: []string{"get"}, Name: agentScheduleCreatorPolicyName},
	// The AgentSchedule provenance admission policy and its binding, read by
	// name before a migrated schedule is admitted and for the PlatformAgent's
	// ProvenancePolicy condition (provenancePolicyInPlace).
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicies"}, Verbs: []string{"get"}, Name: agentScheduleProvenancePolicyName},
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicybindings"}, Verbs: []string{"get"}, Name: agentScheduleProvenancePolicyName},
	// The unattended writes admission policy and its binding, read by name
	// at each pass for the operator's record of
	// spec.schedules.unattendedWrites (readUnattendedWritesPolicy).
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicies"}, Verbs: []string{"get"}, Name: unattendedWritesPolicyName},
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicybindings"}, Verbs: []string{"get"}, Name: unattendedWritesPolicyName},
	// The admission policies that pin the helpers and fleet-audit profiles,
	// and their bindings, read by name for the broker's helper route switches
	// and the fleet-audit built-ins (readProfilePin).
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicies"}, Verbs: []string{"get"}, Name: helpersProfilePinPolicyName},
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicybindings"}, Verbs: []string{"get"}, Name: helpersProfilePinPolicyName},
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicies"}, Verbs: []string{"get"}, Name: fleetAuditProfilePinPolicyName},
	{Group: "admissionregistration.k8s.io", Resources: []string{"validatingadmissionpolicybindings"}, Verbs: []string{"get"}, Name: fleetAuditProfilePinPolicyName},
	{Group: "coordination.k8s.io", Resources: []string{"leases"}, Verbs: rbacReadVerbs},
	{Group: "coordination.k8s.io", Resources: []string{"leases"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	{Group: "node.k8s.io", Resources: []string{"runtimeclasses"}, Verbs: rbacReadVerbs},
	// storageclasses: growDataClaim reads a data claim's class by name.
	{Group: "storage.k8s.io", Resources: []string{"storageclasses"}, Verbs: []string{"get"}},
	{Group: "networking.k8s.io", Resources: []string{"networkpolicies"}, Verbs: rbacReadVerbs},
	{Group: "networking.k8s.io", Resources: []string{"networkpolicies"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	{Group: "networking.k8s.io", Resources: []string{"ingresses"}, Verbs: rbacReadVerbs},
	{Group: "networking.gke.io", Resources: []string{"fqdnnetworkpolicies"}, Verbs: rbacReadVerbs},
	{Group: "networking.gke.io", Resources: []string{"fqdnnetworkpolicies"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	{Group: "policy", Resources: []string{"poddisruptionbudgets"}, Verbs: rbacReadVerbs},
	{Group: "policy", Resources: []string{"poddisruptionbudgets"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	// The cluster-scoped RBAC kinds keep every verb: the per-agent ClusterRoles
	// and bindings have computed names. Roles and RoleBindings are rendered in
	// the agent's namespace and the profile namespace only, so their writes
	// are namespaced; the informers keep the reads cluster-wide.
	{Group: "rbac.authorization.k8s.io", Resources: []string{"clusterroles", "clusterrolebindings"}, Verbs: rbacWriteVerbs},
	{Group: "rbac.authorization.k8s.io", Resources: []string{"roles", "rolebindings"}, Verbs: rbacReadVerbs},
	{Group: "rbac.authorization.k8s.io", Resources: []string{"roles", "rolebindings"}, Verbs: rbacNamespacedWriteVerbs, Namespaced: true},
	// `bind` on system:auth-delegator, which the operator uses under mode:
	// next to grant the auth callout TokenReview. Probed WITH the name,
	// because the grant is scoped by resourceNames and a scoped grant does
	// not authorize an unscoped request — probing without it asks for more
	// than the marker declares and reports a shortfall that is not real.
	{Group: "rbac.authorization.k8s.io", Resources: []string{"clusterroles"}, Verbs: []string{"bind"}, Name: a2aAuthDelegatorRole},
	{Group: "authentication.k8s.io", Resources: []string{"tokenreviews"}, Verbs: []string{"create"}},
	{Group: "apiextensions.k8s.io", Resources: []string{"customresourcedefinitions"}, Verbs: rbacReadVerbs},
	// The GitOps reconcilers' objects: held only so the agent's minimal role,
	// which grants them, passes escalation prevention.
	{Group: "argoproj.io", Resources: []string{"applications"}, Verbs: rbacReadVerbs},
	{Group: "kustomize.toolkit.fluxcd.io", Resources: []string{"kustomizations"}, Verbs: rbacReadVerbs},
	{Group: "source.toolkit.fluxcd.io", Resources: []string{"gitrepositories", "ocirepositories"}, Verbs: rbacReadVerbs},
	{Group: "configsync.gke.io", Resources: []string{"rootsyncs", "reposyncs"}, Verbs: rbacReadVerbs},
}

// describePermission renders one (verb, resource, group) the way kubectl
// auth can-i reports it: "patch poddisruptionbudgets.policy", "list pods".
func describePermission(verb, group, resource string) string {
	if group == "" {
		return verb + " " + resource
	}
	return verb + " " + resource + "." + group
}

// permissionTuple is one review to send: the flattened (verb, resource) form
// of requiredPermissions, in declaration order.
type permissionTuple struct {
	group, resource, subresource, verb string
	name                               string
	namespaced                         bool
	// label is how the denied list names the tuple; for a namespaced tuple
	// it carries the operator-namespace mark, and baseLabel is the same
	// without it, for the per-agent-namespace probes to mark their own way.
	label, baseLabel string
}

// deniedPermission is one denied review: its label for the condition message
// and the namespace it was asked about ("" for a cluster-wide review and for
// the operator's own namespace), so a reconcile can report the denials that
// concern its agent and not another namespace's.
type deniedPermission struct {
	label     string
	namespace string
	// builtinScheduleWrite marks the built-in renderer's writes on
	// agentschedules: the renderer reports their refusal itself
	// (WritesForbidden), so DeniedFor leaves them out and an older Role
	// doesn't degrade the agent.
	builtinScheduleWrite bool
}

// isBuiltinScheduleWrite is a tuple the built-in schedule renderer writes with.
func isBuiltinScheduleWrite(t permissionTuple) bool {
	return t.group == "kubeagents.x-k8s.io" && t.resource == "agentschedules" && t.subresource == "" &&
		slices.Contains(agentScheduleWriteVerbs, t.verb)
}

func flattenRequiredPermissions() []permissionTuple {
	var tuples []permissionTuple
	for _, permission := range requiredPermissions {
		for _, fullResource := range permission.Resources {
			resource, subresource, _ := strings.Cut(fullResource, rbacSubresourceSeparator)
			for _, verb := range permission.Verbs {
				label := describePermission(verb, permission.Group, fullResource)
				if permission.Name != "" {
					label += " (" + permission.Name + ")"
				}
				baseLabel := label
				if permission.Namespaced {
					label += rbacNamespacedLabelSuffix
				}
				tuples = append(tuples, permissionTuple{
					group: permission.Group, resource: resource, subresource: subresource, verb: verb,
					name:       permission.Name,
					namespaced: permission.Namespaced,
					label:      label,
					baseLabel:  baseLabel,
				})
			}
		}
	}
	return tuples
}

// probeRBAC asks the API server, one SelfSubjectAccessReview per (verb,
// resource), whether the caller holds every permission in
// requiredPermissions, up to rbacProbeConcurrency at a time. It returns the
// denied ones in declaration order. An error means the probe could not run
// and says nothing about permissions; callers must not read it as a denial.
//
// A cluster-scoped tuple is reviewed with no namespace: both install paths
// bind the ClusterRole through a ClusterRoleBinding, so cluster-wide is the
// grant being checked. A namespaced tuple is reviewed in namespace, the
// operator's own, where both paths bind the Role, and once more in each of
// agentNamespaces: the namespaces of the PlatformAgents the controller has
// reconciled that are not the operator's own, and the profile namespaces it
// has seen exist. An agent outside the install namespace writes under a
// RoleBinding nobody installs by default, and the profile namespace under the
// one the chart renders there, so without this second review the probe passes
// while every write in those namespaces fails forbidden. An empty namespace
// (under `make run`, off the cluster) reviews
// the operator-namespace tuple cluster-wide, which the developer's own
// credential answers.
func probeRBAC(ctx context.Context, reviews authorizationv1client.SelfSubjectAccessReviewInterface, namespace string, agentNamespaces []string) ([]deniedPermission, error) {
	type probe struct {
		tuple     permissionTuple
		namespace string
		label     string
	}
	var probes []probe
	for _, tuple := range flattenRequiredPermissions() {
		if !tuple.namespaced {
			probes = append(probes, probe{tuple: tuple, label: tuple.label})
			continue
		}
		probes = append(probes, probe{tuple: tuple, namespace: namespace, label: tuple.label})
		for _, agentNamespace := range agentNamespaces {
			probes = append(probes, probe{tuple: tuple, namespace: agentNamespace,
				label: tuple.baseLabel + fmt.Sprintf(rbacAgentNamespaceLabelFormat, agentNamespace)})
		}
	}
	denied := make([]bool, len(probes))
	errs := make([]error, len(probes))
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()

	var wg sync.WaitGroup
	slots := make(chan struct{}, rbacProbeConcurrency)
	for i, p := range probes {
		wg.Add(1)
		go func(i int, p probe) {
			defer wg.Done()
			select {
			case slots <- struct{}{}:
				defer func() { <-slots }()
			case <-ctx.Done():
				errs[i] = ctx.Err()
				return
			}
			attributes := &authorizationv1.ResourceAttributes{
				Group:       p.tuple.group,
				Resource:    p.tuple.resource,
				Subresource: p.tuple.subresource,
				Name:        p.tuple.name,
				Verb:        p.tuple.verb,
				Namespace:   p.namespace,
			}
			review := &authorizationv1.SelfSubjectAccessReview{
				Spec: authorizationv1.SelfSubjectAccessReviewSpec{ResourceAttributes: attributes},
			}
			result, err := reviews.Create(ctx, review, metav1.CreateOptions{})
			if err != nil {
				errs[i] = fmt.Errorf("SelfSubjectAccessReview for %s: %w", p.label, err)
				cancel() // one failure fails the probe; stop paying for the rest
				return
			}
			denied[i] = !result.Status.Allowed
		}(i, p)
	}
	wg.Wait()

	// Report the failure that started the cancellation rather than the
	// cancellations it caused; if only cancellations remain, the caller's
	// own context expired.
	var cancelled error
	for _, err := range errs {
		if err == nil {
			continue
		}
		if errors.Is(err, context.Canceled) {
			cancelled = err
			continue
		}
		return nil, err
	}
	if cancelled != nil {
		return nil, cancelled
	}
	var out []deniedPermission
	for i, p := range probes {
		if denied[i] {
			// The operator's own namespace is reported to every agent, like a
			// cluster-wide denial; only another agent namespace is filtered.
			deniedNamespace := ""
			if p.namespace != namespace {
				deniedNamespace = p.namespace
			}
			out = append(out, deniedPermission{label: p.label, namespace: deniedNamespace,
				builtinScheduleWrite: isBuiltinScheduleWrite(p.tuple)})
		}
	}
	return out, nil
}

// RBACChecker holds the most recent probe result and, once started as a
// manager Runnable, refreshes it every interval off the reconcile path. A nil
// *RBACChecker, which is what tests and the golden harness supply, never
// probes and reports nothing denied.
type RBACChecker struct {
	reviews authorizationv1client.SelfSubjectAccessReviewInterface
	// namespace is where the namespaced permissions are probed: the
	// operator's own, where both install paths bind the Role. Empty off the
	// cluster, which probes them cluster-wide instead.
	namespace string
	// interval and timeout are fields so tests can shorten them.
	interval time.Duration
	timeout  time.Duration

	// probeMu serializes probes. The ticker and Observe can start one each,
	// and every probe snapshots the namespace set when it starts and stores
	// its result when it ends; two in flight at once would let the earlier,
	// staler snapshot finish last and overwrite the fresher answer. Not mu,
	// which the reconcile worker takes to read the answer and must not wait
	// on a probe for.
	probeMu sync.Mutex
	mu      sync.Mutex
	denied  []deniedPermission
	probed  bool
	// agentNamespaces are the namespaces of reconciled PlatformAgents other
	// than the operator's own, each probed for the namespaced permissions
	// too. Observe adds one and Forget removes it.
	agentNamespaces map[string]struct{}
}

// NewRBACChecker returns a checker that probes through reviews, asking about
// namespace for the permissions the markers declare namespaced.
func NewRBACChecker(reviews authorizationv1client.SelfSubjectAccessReviewInterface, namespace string) *RBACChecker {
	return &RBACChecker{reviews: reviews, namespace: namespace, interval: rbacReprobeInterval, timeout: RBACProbeTimeout,
		agentNamespaces: map[string]struct{}{}}
}

// Observe tells the checker a PlatformAgent lives in namespace. The first
// time it hears of a namespace that is not the operator's it probes before it
// returns, on the caller's goroutine, so the reconcile that called it reads
// the answer on its next line and writes the status that names the missing
// Role and RoleBinding in the same pass. A probe left running in the
// background would hand that reconcile an empty answer; a reconcile that
// makes no Secret write (the upgrade case, where the kube-proxy TLS Secret
// already exists) then gets no error backoff and no status for fifteen
// minutes. This is the one probe that runs on the reconcile worker: once per
// new namespace, bounded by the checker's timeout; the ticker covers the
// namespace from then on.
func (c *RBACChecker) Observe(namespace string) {
	if c == nil || c.reviews == nil || namespace == "" || namespace == c.namespace {
		return
	}
	c.mu.Lock()
	_, known := c.agentNamespaces[namespace]
	if !known {
		c.agentNamespaces[namespace] = struct{}{}
	}
	c.mu.Unlock()
	if known {
		return
	}
	if _, err := c.Probe(context.Background()); err != nil {
		logf.Log.WithName(rbacProbeLogName).Error(err, "RBAC self-check could not probe a PlatformAgent's namespace; the ticker retries", "namespace", namespace)
	}
}

// Forget drops a namespace Observe added, when its PlatformAgent is deleted,
// so a namespace that goes away with its RoleBinding does not stand as a
// denial for the agents that remain.
func (c *RBACChecker) Forget(namespace string) {
	if c == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	delete(c.agentNamespaces, namespace)
	kept := c.denied[:0]
	for _, d := range c.denied {
		if d.namespace != namespace {
			kept = append(kept, d)
		}
	}
	c.denied = kept
}

// sortedAgentNamespaces is the Observe set in a stable order, for the probe.
func (c *RBACChecker) sortedAgentNamespaces() []string {
	c.mu.Lock()
	defer c.mu.Unlock()
	out := make([]string, 0, len(c.agentNamespaces))
	for namespace := range c.agentNamespaces {
		out = append(out, namespace)
	}
	slices.Sort(out)
	return out
}

// Probe runs the self-check now under the checker's timeout, remembers the
// answer, and returns it. main.go calls it once before the manager starts so
// the boot log carries the result before any reconcile; the ticker calls it
// after. A probe that cannot run keeps the previous answer: a transient API
// error must neither raise a false alarm nor clear a real one.
func (c *RBACChecker) Probe(ctx context.Context) ([]string, error) {
	if c == nil || c.reviews == nil {
		return nil, nil
	}
	c.probeMu.Lock()
	defer c.probeMu.Unlock()
	ctx, cancel := context.WithTimeout(ctx, c.timeout)
	defer cancel()
	denied, err := probeRBAC(ctx, c.reviews, c.namespace, c.sortedAgentNamespaces())
	if err != nil {
		return nil, err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	// Forget runs under mu alone, so a namespace can leave agentNamespaces
	// while this probe is in flight with a snapshot that still names it.
	// Keep only the denials of namespaces still observed, or the probe would
	// write the forgotten namespace's denials back over what Forget removed.
	kept := denied[:0]
	for _, d := range denied {
		if _, observed := c.agentNamespaces[d.namespace]; d.namespace == "" || observed {
			kept = append(kept, d)
		}
	}
	denied = kept
	if c.probed && !slices.Equal(c.denied, denied) {
		logf.Log.WithName(rbacProbeLogName).Info("RBAC self-check result changed", "denied", labelsOf(denied))
	}
	c.denied = denied
	c.probed = true
	return labelsOf(denied), nil
}

func labelsOf(denied []deniedPermission) []string {
	out := make([]string, 0, len(denied))
	for _, d := range denied {
		out = append(out, d.label)
	}
	return out
}

// Denied returns the last probe's denials. It never talks to the API server:
// the reconcile worker reads the answer, the ticker produces it.
func (c *RBACChecker) Denied() []string {
	if c == nil {
		return nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	return labelsOf(c.denied)
}

// DeniedFor returns the last probe's denials that concern an agent whose
// namespaces are the ones given (its own and its profile namespace): every
// cluster-wide and operator-namespace denial, plus the ones probed in those
// namespaces. A denial in some other agent's namespace is that agent's
// condition, not this one's.
func (c *RBACChecker) DeniedFor(namespaces ...string) []string {
	if c == nil {
		return nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	var out []string
	for _, d := range c.denied {
		if d.builtinScheduleWrite {
			continue
		}
		if d.namespace == "" || slices.Contains(namespaces, d.namespace) {
			out = append(out, d.label)
		}
	}
	return out
}

// AgentProfileAccessDenied returns the boot probe's denials on agentprofiles
// and its subresources. An informer on a kind the role cannot list never syncs,
// and the manager exits when a cache fails to sync, so the callers registering
// an AgentProfile informer skip it while this is non-empty. That keeps an
// image deployed ahead of its ClusterRole running everything else, which is
// the self-check's rule for an optional path. Restart after fixing the role.
func AgentProfileAccessDenied(c *RBACChecker) []string {
	denied := c.Denied()
	if len(denied) == 0 {
		return nil
	}
	var out []string
	for _, tuple := range flattenRequiredPermissions() {
		if tuple.resource == "agentprofiles" && slices.Contains(denied, tuple.label) {
			out = append(out, tuple.label)
		}
	}
	return out
}

// TierAccessDenied returns the boot probe's denials on tiers, as
// AgentProfileAccessDenied does for agentprofiles: an operator image deployed
// ahead of its ClusterRole skips the Tier controller rather than crashloop.
func TierAccessDenied(c *RBACChecker) []string {
	denied := c.Denied()
	if len(denied) == 0 {
		return nil
	}
	var out []string
	for _, tuple := range flattenRequiredPermissions() {
		if tuple.resource == "tiers" && slices.Contains(denied, tuple.label) {
			out = append(out, tuple.label)
		}
	}
	return out
}

// AgentScheduleAccessDenied returns the boot probe's denials on
// agentschedules, as TierAccessDenied does for tiers: an operator image
// deployed ahead of its ClusterRole skips the AgentSchedule controller rather
// than crashloop.
//
// Only the reads and the status write count: the built-in renderer's writes
// (agentScheduleWriteVerbs, on the namespaced Role) don't, so an older Role that lacks them
// keeps the schedule controller running, and the renderer reports the
// refusal itself (reconcileBuiltinSchedules).
// ScheduleRunnersReadDenied is the read verbs on schedulerunners the
// operator's role lacks: with any of them missing the ScheduleRunners watch
// would never sync, so it isn't registered.
func ScheduleRunnersReadDenied(c *RBACChecker) []string {
	denied := c.Denied()
	if len(denied) == 0 {
		return nil
	}
	var out []string
	for _, tuple := range flattenRequiredPermissions() {
		if tuple.resource == "schedulerunners" && slices.Contains(rbacReadVerbs, tuple.verb) && slices.Contains(denied, tuple.label) {
			out = append(out, tuple.label)
		}
	}
	return out
}

func AgentScheduleAccessDenied(c *RBACChecker) []string {
	denied := c.Denied()
	if len(denied) == 0 {
		return nil
	}
	var out []string
	for _, tuple := range flattenRequiredPermissions() {
		if isBuiltinScheduleWrite(tuple) {
			continue
		}
		if tuple.resource == "agentschedules" && slices.Contains(denied, tuple.label) {
			out = append(out, tuple.label)
		}
	}
	return out
}

// Start re-probes every interval until ctx is cancelled. It satisfies
// manager.Runnable; main.go adds the checker to the manager after the boot
// probe.
func (c *RBACChecker) Start(ctx context.Context) error {
	if c == nil || c.reviews == nil {
		return nil
	}
	ticker := time.NewTicker(c.interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
			if _, err := c.Probe(ctx); err != nil && ctx.Err() == nil {
				logf.Log.WithName(rbacProbeLogName).Error(err, "RBAC self-check could not run; keeping the previous result")
			}
		}
	}
}

// NeedLeaderElection reports false: the probe is about this pod's own
// identity, so every replica runs it, leader or not.
func (c *RBACChecker) NeedLeaderElection() bool { return false }

// rbacIncompleteMessage is the condition message for a set of denials. The
// cause follows the denials: skew (RBACIncompleteCause) when any denial is
// cluster-wide or in the operator's namespace, the missing Role and
// RoleBinding (rbacAgentNamespaceCause) when every denial is in the agent's
// own namespace, and both when the two mix. An agent outside the install
// namespace must not be told to re-apply manifests that would change nothing.
func rbacIncompleteMessage(denied []string) string {
	agentNamespaceDenials := 0
	for _, label := range denied {
		if strings.Contains(label, rbacAgentNamespaceLabelMark) {
			agentNamespaceDenials++
		}
	}
	cause := RBACIncompleteCause
	switch {
	case len(denied) > 0 && agentNamespaceDenials == len(denied):
		cause = rbacAgentNamespaceCause
	case agentNamespaceDenials > 0:
		cause = RBACIncompleteCause + "; " + rbacAgentNamespaceCause
	}
	return rbacIncompleteMessagePrefix + strings.Join(denied, ", ") + "; " + cause + "."
}

// reportRBACSkew writes or clears the Degraded/RBACIncomplete condition on
// agent to match the checker's last answer, and reports whether any
// permission is denied right now — the caller polls while that is true, since
// the fix (someone re-applying the manifests) triggers no reconcile of its
// own. It leaves a Degraded condition with any other reason alone:
// updateStatusReady owns InvalidGitRepoURL, and two problems at once should
// not make the condition flap between them on every pass — the boot log line
// still names the denied permissions in that case.
func (r *PlatformAgentReconciler) reportRBACSkew(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	r.RBAC.Observe(agent.Namespace)
	// The profile namespace is observed where the reconcile first sees it
	// exist (reconcileProfileFence); its denials are this agent's too.
	denied := r.RBAC.DeniedFor(agent.Namespace, profileNamespaceName(agent))
	degraded := len(denied) > 0
	existing := meta.FindStatusCondition(agent.Status.Conditions, degradedConditionType)
	ownsCondition := existing == nil || existing.Reason == reasonRBACIncomplete

	if !degraded {
		if existing == nil || existing.Reason != reasonRBACIncomplete {
			return false, nil
		}
		meta.RemoveStatusCondition(&agent.Status.Conditions, degradedConditionType)
		return false, r.Status().Update(ctx, agent)
	}
	if !ownsCondition {
		return true, nil
	}
	message := rbacIncompleteMessage(denied)
	if existing != nil && existing.Status == metav1.ConditionTrue && existing.Message == message {
		return true, nil
	}
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{
		Type:               degradedConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             reasonRBACIncomplete,
		Message:            message,
		ObservedGeneration: agent.Generation,
		LastTransitionTime: metav1.Now(),
	})
	return true, r.Status().Update(ctx, agent)
}
