package controller

import (
	"context"
	"fmt"
	"reflect"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The profile namespace (#3655; #3660, "Execution"). Profile worker pods and
// their ServiceAccounts run in a namespace of their own, <agent-ns>-profiles,
// so profile work never takes a session slot: the session quota counts every
// pod in the agent's namespace. The chart creates the namespace, next to the
// release namespace, and the operator never does: creating and deleting
// Namespaces is a cluster-scoped grant that can't be narrowed by name on
// create, which is more than a controller should hold for one namespace it
// knows the name of. What the operator renders inside it (the quota and the
// network policy here, the identities and pods later) carries no owner
// reference, because one can't point across namespaces. Uninstalling the
// release deletes the namespace and everything in it.

// The markers the chart puts on the profile namespace, which the operator
// requires before it treats a namespace of that name as the profile
// namespace. Anyone who can create a Namespace could create one with this
// name first, and its pods would then be admitted to the bus and LiteLLM.
// The markers can be copied by such a creator, so they are not a guarantee:
// they stop a namespace that merely shares the name, not one made to pass.
// Helm won't adopt an existing namespace that lacks its release annotations,
// so a squatter who doesn't copy those surfaces as a failed install; one who
// does is someone with Namespace create, which is close to cluster admin. A
// kustomize or hand install sets the markers too.
const (
	profileNamespaceComponent      = "profiles"
	helmReleaseNamespaceAnnotation = "meta.helm.sh/release-namespace"
	profileNamespaceComponentLabel = "app.kubernetes.io/component"
)

// The component labels of what the operator renders into the profile
// namespace, the test renderedByAgent applies to objects that can't carry
// an owner reference.
const (
	profileQuotaComponent  = "profile-quota"
	profileNetpolComponent = "profile-netpol"
)

// A deleted PlatformAgent's finalizer retries a refused delete of its
// profile quota for profileQuotaReleaseAfter from the deletion, every
// profileQuotaRetryEvery, then releases and leaves the quota for a later
// PlatformAgent to adopt (adoptLeftoverProfileQuotas). Two minutes clears a
// transient refusal (an API server restart, a webhook timing out) and is
// short beside a helm uninstall's own wait; a refusal from RBAC or an
// admission policy doesn't clear by waiting, so a longer bound only delays
// the release. A var so tests can shorten it.
var (
	profileQuotaReleaseAfter = 2 * time.Minute
	profileQuotaRetryEvery   = 10 * time.Second
)

// The Events the profile quota's removal on deletion and its adoption write
// on the PlatformAgent.
const (
	reasonProfileQuotaLeft    = "ProfileQuotaLeft"
	reasonProfileQuotaAdopted = "ProfileQuotaAdopted"
)

// The suffixes the profile namespace and the objects in it are named with.
const (
	profileNamespaceSuffix = "-profiles"
	profileQuotaSuffix     = "-profile-quota"
	profileNetpolSuffix    = "-profile-netpol"
)

// profileNamespaceName is the namespace profile work runs in.
func profileNamespaceName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Namespace + profileNamespaceSuffix
}

// ProfileNamespaceName is profileNamespaceName for the webhook, which names
// the namespace in its warning on an agent outside the operator's namespace.
func ProfileNamespaceName(agent *agentv1alpha1.PlatformAgent) string {
	return profileNamespaceName(agent)
}

// profileNamespaceOf is the profile namespace for a profile: the one beside
// its own namespace, which is its agent's. It needs no agent, so a profile
// deleted after its agent still finds its ServiceAccounts.
func profileNamespaceOf(p *agentv1alpha1.AgentProfile) string {
	return p.Namespace + profileNamespaceSuffix
}

// agentNamespaceOfProfileServiceAccount is the namespace whose agent renders
// a profile ServiceAccount's map entry, the one beside a profile namespace.
// Any other namespace holds no ServiceAccount the map reads.
func agentNamespaceOfProfileServiceAccount(ns string) (string, bool) {
	agentNS, ok := strings.CutSuffix(ns, profileNamespaceSuffix)
	return agentNS, ok && agentNS != ""
}

// resolveProfileCeiling is spec.harness.tuning.profiles.ceiling, defaulted
// to maxInProgress's resolved value: the profile ceiling replaces kanban's
// in-progress limit, and while both exist an install's footprint shouldn't
// jump when it moves from one to the other (spec-profiles-dispatch.md).
func resolveProfileCeiling(agent *agentv1alpha1.PlatformAgent) int {
	if t := profileTuning(agent); t != nil && t.Ceiling != nil {
		return *t.Ceiling
	}
	// maxInProgress has no maximum of its own (it only capped kanban
	// workers); clamp it to the ceiling's, so the quota arithmetic and the
	// reserves never see a value the ceiling field itself would refuse.
	return min(resolveKanbanMaxInProgress(agent), agentv1alpha1.MaxProfileCeiling)
}

// resolveProfileScriptReserve is the script share (#9351): the CR's
// spec.harness.tuning.profiles.scriptReserve, or, absent,
// DefaultProfileScriptReserve when any of profiles declares spec.scripts and
// 0 otherwise, so an install with no helper scripts sees no change.
func resolveProfileScriptReserve(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) int {
	if t := profileTuning(agent); t != nil && t.ScriptReserve != nil {
		return *t.ScriptReserve
	}
	for i := range profiles {
		if len(profiles[i].Spec.Scripts) > 0 {
			return agentv1alpha1.DefaultProfileScriptReserve
		}
	}
	return 0
}

// profileTuning is spec.harness.tuning.profiles, or nil.
func profileTuning(agent *agentv1alpha1.PlatformAgent) *agentv1alpha1.ProfileTuning {
	if t := agentTuning(agent); t != nil {
		return t.Profiles
	}
	return nil
}

// profileIntOr is one of the interval fields, or its default.
func profileIntOr(agent *agentv1alpha1.PlatformAgent, field func(*agentv1alpha1.ProfileTuning) *int, def int) int {
	if t := profileTuning(agent); t != nil {
		if v := field(t); v != nil {
			return *v
		}
	}
	return def
}

// The dispatcher's intervals, defaulted (contract on #3655, section 5).
func resolveProfileLeaseSeconds(agent *agentv1alpha1.PlatformAgent) int {
	return profileIntOr(agent, func(t *agentv1alpha1.ProfileTuning) *int { return t.LeaseSeconds }, agentv1alpha1.DefaultProfileLeaseSeconds)
}

func resolveProfileRenewSeconds(agent *agentv1alpha1.PlatformAgent) int {
	return profileIntOr(agent, func(t *agentv1alpha1.ProfileTuning) *int { return t.RenewSeconds }, agentv1alpha1.DefaultProfileRenewSeconds)
}

func resolveProfileRestartGraceSeconds(agent *agentv1alpha1.PlatformAgent) int {
	return profileIntOr(agent, func(t *agentv1alpha1.ProfileTuning) *int { return t.RestartGraceSeconds }, agentv1alpha1.DefaultProfileRestartGraceSeconds)
}

// resolveProfileMaxTaskDeadline is the install's task deadline cap: what the
// dispatch config clamps every profile task's deadline to, and the auth
// callout's longest task credential. One resolver for both, so they can't
// disagree and the dispatcher never issues a credential the callout refuses.
func resolveProfileMaxTaskDeadline(agent *agentv1alpha1.PlatformAgent) time.Duration {
	return time.Duration(profileIntOr(agent, func(t *agentv1alpha1.ProfileTuning) *int { return t.MaxTaskDeadlineSeconds }, agentv1alpha1.DefaultProfileMaxTaskDeadlineSeconds)) * time.Second
}

func resolveProfileAcceptTimeoutSeconds(agent *agentv1alpha1.PlatformAgent) int {
	return profileIntOr(agent, func(t *agentv1alpha1.ProfileTuning) *int { return t.AcceptTimeoutSeconds }, agentv1alpha1.DefaultProfileAcceptTimeoutSeconds)
}

// resolveProfileWarmReplicas is how many warm worker pods each of profile's
// interactive tiers keeps: spec.harness.tuning.profiles.warmReplicas when it
// is set, on any route. Unset, the session route sizes the profile's pools to
// its concurrency (gke-labs/kube-agents#7014): every session pod hands its
// reads to a profile as children, which run only on those pools, so a pool of
// one serialises them all while the dispatcher would run concurrency of them.
// The dispatcher runs at most concurrency of the profile's children at once
// across its tiers (its top-level tasks share the same pods), so it is split
// over the interactive tiers, rounding up, at least one each. It is held to
// the ceiling, which caps the tasks a pool could serve, and to warmReplicas'
// own maximum. The bound is per profile: idle pools of several profiles may
// together exceed the ceiling, each sized for its own burst. Any
// other route keeps DefaultProfileWarmReplicas, so it renders as before.
func resolveProfileWarmReplicas(agent *agentv1alpha1.PlatformAgent, profile *agentv1alpha1.AgentProfile) int {
	if t := profileTuning(agent); t != nil && t.WarmReplicas != nil {
		return *t.WarmReplicas
	}
	if profile == nil || resolveA2ADefaultRoute(agent) != agentv1alpha1.DefaultRouteSession {
		return agentv1alpha1.DefaultProfileWarmReplicas
	}
	perTier := int(profile.Spec.Concurrency)
	if tiers := profileInteractiveTiers(profile); tiers > 1 {
		perTier = (perTier + tiers - 1) / tiers
	}
	return max(agentv1alpha1.DefaultProfileWarmReplicas,
		min(perTier, resolveProfileCeiling(agent), agentv1alpha1.MaxProfileWarmReplicas))
}

// interactiveProfileTiers counts the warm pools the profiles need: one per
// (profile, tier) whose tier's mode is interactive (#3659), of a profile that
// isn't scriptsOnly (warmPoolTier).
func interactiveProfileTiers(profiles []agentv1alpha1.AgentProfile) int {
	n := 0
	for i := range profiles {
		n += profileInteractiveTiers(&profiles[i])
	}
	return n
}

// profileInteractiveTiers counts one profile's interactive tiers that get a
// warm pool (warmPoolTier): the warm pools it needs.
func profileInteractiveTiers(profile *agentv1alpha1.AgentProfile) int {
	n := 0
	for _, tier := range profile.AllowedTierList() {
		if warmPoolTier(profile, tier) {
			n++
		}
	}
	return n
}

// profileQuotaHard is the profile namespace's quota, one entry per key.
//
// pods covers the three kinds of pod the namespace runs: the warm workers
// (resolveProfileWarmReplicas for each interactive (profile, tier)), one rollout surge pod
// per warm pool, and the Job pods (unattended tasks', and at any tier
// permit-carrying ones', #5646), which the dispatcher holds to the ceiling and the script share. Interactive tasks run in the warm workers, so they
// add no pods. Like the session quota, the key is `pods`, which counts
// non-terminal pods only, and a pod in its deletion grace period is not yet
// terminal. Where Job mode can run (the chart's Job policy signal and any
// bound profile, since every profile has Job templates), a task's slot is free once its Job
// is deleted, so the next Job's pod can start while the last one's still
// terminates: a second ceiling's worth covers one terminating Job pod per
// slot. The script share's runs (#9351) run on Jobs outside the ceiling, so
// the share joins the ceiling in both. It is the only key for now; requests.cpu and
// requests.memory join the map once the sizing budget gives them values,
// and adding one is a line here.
func profileQuotaHard(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) map[corev1.ResourceName]int64 {
	var pools, warm int
	for i := range profiles {
		n := profileInteractiveTiers(&profiles[i])
		pools += n
		warm += n * resolveProfileWarmReplicas(agent, &profiles[i])
	}
	jobs := resolveProfileCeiling(agent)
	// Under Job mode every profile has Job templates (its unattended tasks',
	// and at every tier its permit-carrying ones', #5646), so the Job pods'
	// budget doubles whenever any profile is bound. The script share's runs
	// (#9351) run only there, outside the ceiling, so it grows by them too.
	if dispatcherJobPolicyRendered() && len(profiles) > 0 {
		jobs = 2 * (jobs + resolveProfileScriptReserve(agent, profiles))
	}
	return map[corev1.ResourceName]int64{
		corev1.ResourcePods: int64(warm + pools + jobs),
	}
}

func profileQuotaName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + profileQuotaSuffix
}

func buildProfileQuota(agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) *corev1.ResourceQuota {
	hard := corev1.ResourceList{}
	for key, n := range profileQuotaHard(agent, profiles) {
		hard[key] = *resource.NewQuantity(n, resource.DecimalSI)
	}
	return &corev1.ResourceQuota{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "ResourceQuota"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      profileQuotaName(agent),
			Namespace: profileNamespaceName(agent),
			Labels:    a2aLabels(agent, profileQuotaComponent),
		},
		Spec: corev1.ResourceQuotaSpec{Hard: hard},
	}
}

func profileNetpolName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + profileNetpolSuffix
}

// buildProfileNetworkPolicy fences every pod in the profile namespace: no
// ingress, and egress to DNS, the bus, LiteLLM and the credential broker's
// credentialed port only. The broker is where a worker's kubectl and gcloud
// run (#3889); its side admits the profile namespace, and confines each call
// to the task's cluster, once a profile identity exists
// (credential_proxy_profiles.go). The egress is unconditional: a namespace
// that exists only for profiles needs no second gate, and the broker's
// TokenReview refuses any pod the identity map doesn't name. Egress to
// kube-proxy, where a worker's kubectl goes once a pass routes it there, is
// added by withProfileKubeProxyEgress.
func buildProfileNetworkPolicy(agent *agentv1alpha1.PlatformAgent, dnsClusterIPs []string) *networkingv1.NetworkPolicy {
	return &networkingv1.NetworkPolicy{
		TypeMeta: metav1.TypeMeta{APIVersion: "networking.k8s.io/v1", Kind: "NetworkPolicy"},
		ObjectMeta: metav1.ObjectMeta{
			Name:      profileNetpolName(agent),
			Namespace: profileNamespaceName(agent),
			Labels:    a2aLabels(agent, profileNetpolComponent),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: metav1.LabelSelector{},
			PolicyTypes: []networkingv1.PolicyType{
				networkingv1.PolicyTypeIngress,
				networkingv1.PolicyTypeEgress,
			},
			Egress: []networkingv1.NetworkPolicyEgressRule{
				{
					Ports: []networkingv1.NetworkPolicyPort{udpPort(a2aDNSPort), tcpPort(a2aDNSPort)},
					To:    clusterDNSPeers(dnsClusterIPs),
				},
				{
					Ports: []networkingv1.NetworkPolicyPort{tcpPort(a2aNATSClientPort)},
					To: []networkingv1.NetworkPolicyPeer{
						namespacedPodPeer(agent.Namespace, map[string]string{
							labelPartOf:       a2aPartOf,
							a2aComponentLabel: "nats",
						}),
					},
				},
				{
					Ports: []networkingv1.NetworkPolicyPort{
						tcpPort(a2aLiteLLMServicePort),
						tcpPort(a2aLiteLLMUpstreamPort),
						tcpPort(a2aLiteLLMContainerPort),
					},
					To: []networkingv1.NetworkPolicyPeer{
						namespacedPodPeer(agent.Namespace, map[string]string{"app": "litellm"}),
					},
				},
				{
					Ports: []networkingv1.NetworkPolicyPort{tcpPort(credentialProxyPort)},
					To:    profileBrokerPeers(agent),
				},
			},
		},
	}
}

// profileBrokerPeers is the broker in the agent's namespace, and the exec
// tier while it renders: /v1/exec admits the profile role on both.
func profileBrokerPeers(agent *agentv1alpha1.PlatformAgent) []networkingv1.NetworkPolicyPeer {
	peers := []networkingv1.NetworkPolicyPeer{namespacedPodPeer(agent.Namespace, credentialProxySelector(agent))}
	if credentialProxyExecTierEnabled(agent) {
		peers = append(peers, namespacedPodPeer(agent.Namespace, credentialProxyExecTierSelector(agent)))
	}
	return peers
}

// profileNamespacePeer admits every pod in the profile namespace, for the
// ingress policies of what profile pods reach (the bus and LiteLLM). The
// profile namespace's own fence is what keeps those pods to that list.
func profileNamespacePeer(agent *agentv1alpha1.PlatformAgent) networkingv1.NetworkPolicyPeer {
	return networkingv1.NetworkPolicyPeer{
		NamespaceSelector: &metav1.LabelSelector{MatchLabels: map[string]string{
			corev1.LabelMetadataName:       profileNamespaceName(agent),
			profileNamespaceComponentLabel: profileNamespaceComponent,
		}},
	}
}

// profileNamespaceReady reads the profile namespace through reader, which
// both callers pass uncached: Namespace is a kind neither controller
// watches, and a cached Get would start a cluster-wide informer for it on
// every install. A namespace that doesn't exist is an install the chart
// didn't make it for (a CR applied by hand, or a chart from before #3655):
// profile work renders nothing there, and the operator never creates it.
func profileNamespaceReady(ctx context.Context, reader client.Reader, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	var ns corev1.Namespace
	if err := reader.Get(ctx, types.NamespacedName{Name: profileNamespaceName(agent)}, &ns); err != nil {
		if apierrors.IsNotFound(err) {
			return false, nil
		}
		return false, fmt.Errorf("read the profile namespace %s: %w", profileNamespaceName(agent), err)
	}
	// A namespace being deleted is absent: nothing can be created in it, and
	// the bus and LiteLLM shouldn't admit a namespace whose fence is going.
	if ns.DeletionTimestamp != nil {
		return false, nil
	}
	if ns.Labels[profileNamespaceComponentLabel] != profileNamespaceComponent || ns.Annotations[helmReleaseNamespaceAnnotation] != agent.Namespace {
		logf.FromContext(ctx).Info("a namespace has the profile namespace's name without the chart's markers; treating it as absent",
			"namespace", ns.Name, "want label", profileNamespaceComponentLabel+"="+profileNamespaceComponent,
			"want annotation", helmReleaseNamespaceAnnotation+"="+agent.Namespace)
		return false, nil
	}
	return true, nil
}

// profileNamespaceExists is profileNamespaceReady through the uncached reader.
func (r *PlatformAgentReconciler) profileNamespaceExists(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	return profileNamespaceReady(ctx, r.a2aReader(), agent)
}

// profileNamespaceReading is one answer from profileNamespaceExists, taken
// once and handed to every step of a pass that needs it. Two reads in one
// pass can disagree when the namespace turns ready between them, and a pass
// that dropped the profiles on the first answer and opened the pool gate on
// the second deleted every warm pool (gke-labs/kube-agents#9533).
type profileNamespaceReading struct {
	ready bool
	err   error
}

// readProfileNamespace takes the pass's profileNamespaceReading.
func (r *PlatformAgentReconciler) readProfileNamespace(ctx context.Context, agent *agentv1alpha1.PlatformAgent) profileNamespaceReading {
	ready, err := r.profileNamespaceExists(ctx, agent)
	return profileNamespaceReading{ready: ready, err: err}
}

// reconcileProfileFence applies the profile namespace's fence, and reports
// whether one is in place. reconcileA2ANetworkFences calls it ahead of the
// fences that admit the profile namespace, on the refusal path as well as
// the render path, and admits the namespace only when this returns true: a
// policy that lets profile pods reach the bus is never applied over pods
// their own fence doesn't yet confine.
func (r *PlatformAgentReconciler) reconcileProfileFence(ctx context.Context, agent *agentv1alpha1.PlatformAgent, dnsClusterIPs []string) (bool, error) {
	return r.reconcileProfileFenceRead(ctx, agent, dnsClusterIPs, r.readProfileNamespace(ctx, agent))
}

// reconcileProfileFenceRead is reconcileProfileFence on the pass's reading
// of the namespace, so the fence and the steps after it agree on whether
// the namespace is there. Absent or unread, no fence is applied.
func (r *PlatformAgentReconciler) reconcileProfileFenceRead(ctx context.Context, agent *agentv1alpha1.PlatformAgent, dnsClusterIPs []string, ns profileNamespaceReading) (bool, error) {
	exists, err := ns.ready, ns.err
	if err != nil || !exists {
		if err == nil {
			logf.FromContext(ctx).V(1).Info("profile namespace absent; the chart creates it, and profile work renders nothing until it exists",
				"namespace", profileNamespaceName(agent))
			// Nothing is written there while it is absent (its RoleBinding is
			// absent with it), so its denials must not stand
			// against this agent; Observe adds it back the pass it returns.
			r.RBAC.Forget(profileNamespaceName(agent))
		}
		return false, err
	}
	// The namespace exists, so the operator's writes there are about to
	// start: the RBAC self-check probes the namespaced Role's verbs in it
	// from now on (once inline, then on the ticker), and reportRBACSkew
	// reads the denials as this agent's. handleDeletion forgets it, and so
	// does the branch above once the namespace is gone.
	r.RBAC.Observe(profileNamespaceName(agent))
	kubeProxyEgress, err := r.profileFenceKubeProxyEgress(ctx, agent)
	if err != nil {
		return false, err
	}
	if err := r.applyManaged(ctx, agent, withProfileKubeProxyEgress(buildProfileNetworkPolicy(agent, dnsClusterIPs), agent, kubeProxyEgress)); err != nil {
		return false, fmt.Errorf("failed to apply the profile NetworkPolicy: %w", err)
	}
	return true, nil
}

// profileFenced reports whether the profile namespace's fence is in place,
// for a policy applied outside reconcileA2ANetworkFences (LiteLLM's): the
// namespace carries the chart's markers, and the fence there is this
// agent's. The same test reconcileProfileFence passes before it applies one.
func (r *PlatformAgentReconciler) profileFenced(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	if exists, err := r.profileNamespaceExists(ctx, agent); err != nil || !exists {
		return false, err
	}
	var np networkingv1.NetworkPolicy
	err := r.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &np)
	if apierrors.IsNotFound(err) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return renderedByAgent(&np, agent, profileNetpolComponent), nil
}

// renderedByAgent reports whether obj carries this agent's labels for the
// given component, the test for objects in the profile namespace, which
// can't carry an owner reference.
func renderedByAgent(obj client.Object, agent *agentv1alpha1.PlatformAgent, component string) bool {
	labels := obj.GetLabels()
	return labels[labelInstance] == instanceLabel(agent.Namespace, agent.Name) && labels[a2aComponentLabel] == component
}

// withoutProfilePeer drops the profile namespace from np's ingress, and any
// rule left with no peer, for a pass where the profile fence isn't in place.
func withoutProfilePeer(np *networkingv1.NetworkPolicy, agent *agentv1alpha1.PlatformAgent) {
	want := profileNamespacePeer(agent)
	var rules []networkingv1.NetworkPolicyIngressRule
	for _, rule := range np.Spec.Ingress {
		var from []networkingv1.NetworkPolicyPeer
		for _, peer := range rule.From {
			if !reflect.DeepEqual(peer, want) {
				from = append(from, peer)
			}
		}
		if len(rule.From) > 0 && len(from) == 0 {
			continue
		}
		rule.From = from
		rules = append(rules, rule)
	}
	np.Spec.Ingress = rules
}

// reconcileProfileQuota renders the quota into the profile namespace, when
// this pass fenced it (reconcileA2ANetworkFences' answer, so the quota adds
// no read of its own; LiteLLM's apply site reads the namespace once more). profiles is the list reconcileA2A already holds,
// under its agentProfilesUnreadable guard; nil sizes the quota for the
// ceiling alone.
func (r *PlatformAgentReconciler) reconcileProfileQuota(ctx context.Context, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile, fenced bool) error {
	if !fenced {
		return nil
	}
	if err := r.applyManaged(ctx, agent, buildProfileQuota(agent, profiles)); err != nil {
		return fmt.Errorf("failed to apply the profile ResourceQuota: %w", err)
	}
	r.adoptLeftoverProfileQuotas(ctx, agent)
	return nil
}

// removeProfileQuotaOnDeletion deletes this agent's profile quota while its
// finalizer holds the PlatformAgent. A refused delete is retried until
// profileQuotaReleaseAfter has passed since the deletion; the answer is how
// long to wait before the next try, zero to go on releasing. Past the bound
// it releases with a Warning naming the quota it left, so a deletion never
// hangs on the profile namespace. A lone agent's fence is left for the
// chart's uninstall: the bus fence that admits the namespace is
// garbage-collected after the PlatformAgent, and removing the profile fence
// first would admit an unfenced namespace in between. Beside another agent
// whose own profile fence is in place, handleDeletion removes it
// (deleteProfileFenceBesideAnotherAgent).
func (r *PlatformAgentReconciler) removeProfileQuotaOnDeletion(ctx context.Context, agent *agentv1alpha1.PlatformAgent, now time.Time) time.Duration {
	err := r.deleteProfileQuota(ctx, agent)
	if err == nil {
		return 0
	}
	ns, name := profileNamespaceName(agent), profileQuotaName(agent)
	if agent.DeletionTimestamp != nil && now.Sub(agent.DeletionTimestamp.Time) < profileQuotaReleaseAfter {
		logf.FromContext(ctx).Error(err, "profile namespace: the quota's delete was refused on deletion; retrying",
			"namespace", ns, "quota", name, "releaseAfter", profileQuotaReleaseAfter)
		return profileQuotaRetryEvery
	}
	logf.FromContext(ctx).Error(err, "profile namespace: releasing with the quota left", "namespace", ns, "quota", name)
	r.recordEvent(agent, corev1.EventTypeWarning, reasonProfileQuotaLeft,
		fmt.Sprintf("profile namespace %s: left ResourceQuota %s, whose delete was still refused %s after the deletion: %v. A later PlatformAgent in %s removes it.",
			ns, name, profileQuotaReleaseAfter, err, agent.Namespace))
	return 0
}

// adoptLeftoverProfileQuotas removes a profile quota a deleted PlatformAgent
// left in this agent's profile namespace (removeProfileQuotaOnDeletion), so a
// successor of another name isn't capped by it: Kubernetes enforces every
// quota in a namespace. Only an operator-rendered profile quota whose
// PlatformAgent (<ns>/<name> from <name>-profile-quota in <ns>-profiles) no
// longer exists is removed. A failure is logged and never stops the pass.
func (r *PlatformAgentReconciler) adoptLeftoverProfileQuotas(ctx context.Context, agent *agentv1alpha1.PlatformAgent) {
	var quotas corev1.ResourceQuotaList
	if err := r.a2aReader().List(ctx, &quotas, client.InNamespace(profileNamespaceName(agent)),
		client.MatchingLabels{a2aComponentLabel: profileQuotaComponent, labelManagedBy: fieldOwner}); err != nil {
		r.profileNamespaceFailure(ctx, agent, "list the quotas to adopt a leftover one", err)
		return
	}
	for i := range quotas.Items {
		q := &quotas.Items[i]
		if renderedByAgent(q, agent, profileQuotaComponent) {
			continue
		}
		owner, ok := strings.CutSuffix(q.Name, profileQuotaSuffix)
		if !ok || owner == "" {
			continue
		}
		err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: owner}, &agentv1alpha1.PlatformAgent{})
		if !apierrors.IsNotFound(err) {
			if err != nil {
				r.profileNamespaceFailure(ctx, agent, "read the PlatformAgent a leftover quota names", err)
			}
			continue
		}
		// Preconditioned on what was read, so a PlatformAgent of the old name
		// created since, which applies over the same quota, keeps it.
		switch err := r.Delete(ctx, q, client.Preconditions{UID: &q.UID, ResourceVersion: &q.ResourceVersion}); {
		case apierrors.IsNotFound(err) || apierrors.IsConflict(err):
			continue
		case err != nil:
			r.profileNamespaceFailure(ctx, agent, "remove the leftover quota "+q.Name, err)
			continue
		}
		r.recordEvent(agent, corev1.EventTypeNormal, reasonProfileQuotaAdopted,
			fmt.Sprintf("profile namespace %s: removed ResourceQuota %s, left by deleted PlatformAgent %s", q.Namespace, q.Name, owner))
	}
}

// deleteProfileQuota and deleteProfileFence remove what this agent rendered
// into the profile namespace (deleting the PlatformAgent removes the quota,
// removeProfileQuotaOnDeletion, and leaves the fence for the chart's
// uninstall). Those objects carry no owner reference, so nothing else
// reclaims them. An object of that name that this agent's labels don't mark
// as its own is left to its owner, like the callout's unowned
// ClusterRoleBinding.
func (r *PlatformAgentReconciler) deleteProfileQuota(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	return r.deleteProfileObject(ctx, agent, &corev1.ResourceQuota{ObjectMeta: metav1.ObjectMeta{Name: profileQuotaName(agent), Namespace: profileNamespaceName(agent)}}, r.a2aReader(), profileQuotaComponent)
}

func (r *PlatformAgentReconciler) deleteProfileFence(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	return r.deleteProfileObject(ctx, agent, &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: profileNetpolName(agent), Namespace: profileNamespaceName(agent)}}, r.Client, profileNetpolComponent)
}

func (r *PlatformAgentReconciler) deleteProfileObject(ctx context.Context, agent *agentv1alpha1.PlatformAgent, obj client.Object, reader client.Reader, component string) error {
	if err := reader.Get(ctx, client.ObjectKeyFromObject(obj), obj); err != nil {
		return client.IgnoreNotFound(err)
	}
	if !renderedByAgent(obj, agent, component) {
		return nil
	}
	if err := r.Delete(ctx, obj); client.IgnoreNotFound(err) != nil {
		return fmt.Errorf("delete %s/%s: %w", obj.GetNamespace(), obj.GetName(), err)
	}
	return nil
}

// profileFenceRendered reports whether this agent's profile fence exists: it
// is the first write of reconcileA2ANetworkFences, and it carries no owner
// reference, so an owner test can't see it.
func (r *PlatformAgentReconciler) profileFenceRendered(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, error) {
	var np networkingv1.NetworkPolicy
	err := r.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &np)
	if apierrors.IsNotFound(err) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return renderedByAgent(&np, agent, profileNetpolComponent), nil
}

// agentOfProfileFence maps a NetworkPolicy back to the one agent whose
// profile fence it is, for the watch that re-reconciles that agent when its
// fence changes or is deleted: the fence carries no owner reference, so
// Owns() never sees it. Exactly the agent the fence's name names
// (<agent>-profile-netpol in <agent-ns>-profiles), with no List, so a
// NetworkPolicy writer there can reach one agent at most; ok is false for
// anything else.
func agentOfProfileFence(obj client.Object) (types.NamespacedName, bool) {
	ns, ok := strings.CutSuffix(obj.GetNamespace(), profileNamespaceSuffix)
	if !ok || ns == "" || obj.GetLabels()[a2aComponentLabel] != profileNetpolComponent {
		return types.NamespacedName{}, false
	}
	name, ok := strings.CutSuffix(obj.GetName(), profileNetpolSuffix)
	if !ok || name == "" {
		return types.NamespacedName{}, false
	}
	return types.NamespacedName{Namespace: ns, Name: name}, true
}

// The profile namespace is optional (absent renders nothing), so a failure
// confined to it never blocks work in the agent's own namespace: the
// render, the status, the teardown and the finalizer all carry on, and the
// failure is logged. Each site that touches the profile namespace follows
// that one rule, through profileNamespaceFailure, which logs it, writes a
// Warning Event, and adds it to the pass's collector, from which the status
// writers set the ProfileNamespaceReady condition
// (profile_namespace_condition.go, #3793).
func (r *PlatformAgentReconciler) profileNamespaceFailure(ctx context.Context, agent *agentv1alpha1.PlatformAgent, what string, err error) {
	logf.FromContext(ctx).Error(err, "profile namespace: "+what+"; the agent's own namespace carries on",
		"namespace", profileNamespaceName(agent))
	message := fmt.Sprintf("profile namespace %s: %s failed: %v", profileNamespaceName(agent), what, err)
	r.recordEvent(agent, corev1.EventTypeWarning, reasonProfileNamespaceFailed, message)
	profileNamespaceFailuresFrom(ctx).add(message)
}

// reasonProfileNamespaceFailed is the Warning Event a failure confined to
// the profile namespace writes on the PlatformAgent, and the reason of the
// ProfileNamespaceReady condition that carries it in the status.
const reasonProfileNamespaceFailed = "ProfileNamespaceFailed"

// profileNamespaceError marks a failure confined to the profile namespace
// coming out of reconcileA2ANetworkFences, so its callers can log it rather
// than stop on it.
type profileNamespaceError struct{ err error }

func (e *profileNamespaceError) Error() string { return e.err.Error() }
func (e *profileNamespaceError) Unwrap() error { return e.err }
