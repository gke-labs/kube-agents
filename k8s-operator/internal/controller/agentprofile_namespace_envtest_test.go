package controller

import (
	"context"
	"fmt"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	// Distinct namespace prefixes for tests sharing one envtest API server.
	sharedProfileNamespacePrefix           = "apns"
	sharedProfileTiersNamespacePrefix      = "agentprofile-tiers"
	sharedProfileTierBoundsNamespacePrefix = "agentprofile-tier-bounds"
	sharedPlatformIntervalsNamespacePrefix = "platformagent-intervals"
	sharedPlatformHarnessNamespacePrefix   = "platformagent-session-harness"
	sharedProfileParamsNamespacePrefix     = "agentprofile-parameters"
)

// newSharedProfileAgent returns a PlatformAgent fixture in a fresh namespace
// unique to the calling test invocation so tests in this file can share one
// envtest API server without colliding on <agent-ns> or <agent-ns>-profiles.
func newSharedProfileAgent() *agentv1alpha1.PlatformAgent {
	agent := a2aTestAgent()
	agent.Namespace = uniqueEnvtestNamespace(sharedProfileNamespacePrefix)
	return agent
}

// createSharedNamespace creates name and removes any PlatformAgents left in it
// during t.Cleanup. boundAgentProfiles lists PlatformAgents cluster-wide to
// find the oldest active agent, so leaving one behind would park a later
// test's PlatformAgent on the shared API server.
func createSharedNamespace(t *testing.T, ctx context.Context, c client.Client, name string) {
	t.Helper()
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: name}}); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		cleanupCtx := context.Background()
		var agents agentv1alpha1.PlatformAgentList
		if err := c.List(cleanupCtx, &agents, client.InNamespace(name)); err != nil {
			t.Errorf("list PlatformAgents in %s for cleanup: %v", name, err)
			return
		}
		for i := range agents.Items {
			a := &agents.Items[i]
			if len(a.Finalizers) > 0 {
				a.Finalizers = nil
				if err := c.Update(cleanupCtx, a); err != nil && !apierrors.IsNotFound(err) {
					t.Errorf("clear finalizers on PlatformAgent %s/%s: %v", a.Namespace, a.Name, err)
				}
			}
			if err := c.Delete(cleanupCtx, a); err != nil && !apierrors.IsNotFound(err) {
				t.Errorf("delete PlatformAgent %s/%s: %v", a.Namespace, a.Name, err)
			}
		}
	})
}

// cleanupCalloutClusterRoleBinding removes the cluster-scoped TokenReview
// ClusterRoleBinding created by reconcileA2A so repeated runs do not leave
// cluster-scoped RBAC objects behind on the shared API server.
func cleanupCalloutClusterRoleBinding(t *testing.T, c client.Client, agent *agentv1alpha1.PlatformAgent) {
	t.Helper()
	crbName := a2aCalloutClusterRoleBindingName(agent)
	t.Cleanup(func() {
		crb := &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{Name: crbName}}
		if err := c.Delete(context.Background(), crb); err != nil && !apierrors.IsNotFound(err) {
			t.Errorf("delete callout ClusterRoleBinding %s: %v", crbName, err)
		}
	})
}

// With the profile namespace present, the quota and the fence are applied
// into it, against a real API server.
func TestTheProfileQuotaAndFenceLandInTheNamespace(t *testing.T) {
	c, scheme := startSharedEnvtest(t)
	ctx := context.Background()
	agent := newSharedProfileAgent()
	if err := c.Create(ctx, chartProfileNamespace(agent)); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	fenced, err := r.reconcileProfileFence(ctx, agent, nil)
	if err != nil || !fenced {
		t.Fatalf("fenced=%v err=%v, want true and no error", fenced, err)
	}
	if err := r.reconcileProfileQuota(ctx, agent, nil, true); err != nil {
		t.Fatalf("quota: %v", err)
	}
	var q corev1.ResourceQuota
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace + "-profiles", Name: "test-agent-profile-quota"}, &q); err != nil {
		t.Fatalf("the profile quota: %v", err)
	}
	// No AgentProfiles, so no warm pools: the ceiling alone.
	if pods := q.Spec.Hard[corev1.ResourcePods]; pods.Value() != defaultKanbanMaxInProgress {
		t.Errorf("quota pods = %s, want %d", pods.String(), defaultKanbanMaxInProgress)
	}
	var np networkingv1.NetworkPolicy
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace + "-profiles", Name: "test-agent-profile-netpol"}, &np); err != nil {
		t.Fatalf("the profile fence: %v", err)
	}
	if len(np.OwnerReferences) != 0 || len(q.OwnerReferences) != 0 {
		t.Errorf("owner references on objects in another namespace: quota %v, fence %v", q.OwnerReferences, np.OwnerReferences)
	}
	if fenced, err := r.profileFenced(ctx, agent); err != nil || !fenced {
		t.Errorf("profileFenced = %v, %v, want true", fenced, err)
	}
}

// The bus admits the profile namespace only once that namespace's own fence
// is in place, on the refusal path's fence reconcile as on the render path.
func TestTheNATSFenceAdmitsProfilePodsOnlyWhenTheyAreFenced(t *testing.T) {
	c, scheme := startSharedEnvtest(t)
	ctx := context.Background()
	agent := newSharedProfileAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
	}
	createSharedNamespace(t, ctx, c, agent.Namespace)
	if err := c.Create(ctx, agent); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	admitted := func() bool {
		t.Helper()
		var nats networkingv1.NetworkPolicy
		if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: buildA2ANATSNetworkPolicy(agent).Name}, &nats); err != nil {
			t.Fatalf("the NATS fence: %v", err)
		}
		for _, peer := range nats.Spec.Ingress[0].From {
			if peer.NamespaceSelector != nil && peer.NamespaceSelector.MatchLabels[corev1.LabelMetadataName] == profileNamespaceName(agent) {
				return true
			}
		}
		return false
	}
	if _, _, _, err := r.reconcileA2ANetworkFencesNow(ctx, agent); err != nil {
		t.Fatalf("fences with no profile namespace: %v", err)
	}
	if admitted() {
		t.Error("the NATS fence admits the profile namespace while no fence confines it")
	}
	if err := c.Create(ctx, chartProfileNamespace(agent)); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := r.reconcileA2ANetworkFencesNow(ctx, agent); err != nil {
		t.Fatalf("fences with the profile namespace: %v", err)
	}
	if !admitted() {
		t.Error("the NATS fence does not admit the profile namespace once its fence is in place")
	}
}

// allowedTiers admits read and unattended, once each, and nothing else.
func TestTheAgentProfileCRDBoundsAllowedTiers(t *testing.T) {
	c, _ := startSharedEnvtest(t)
	ctx := context.Background()
	ns := uniqueEnvtestNamespace(sharedProfileTiersNamespacePrefix)
	createSharedNamespace(t, ctx, c, ns)
	for i, tc := range []struct {
		tiers []string
		ok    bool
	}{
		{nil, true},
		{[]string{"read"}, true},
		{[]string{"read", "unattended"}, true},
		// Any DNS label up to 10 characters (#3659): a name with no Tier is
		// the operator's to refuse (TierUnknown), not the CRD's.
		{[]string{"admin"}, true},
		{[]string{"read", "unattended", "oncall", "nightly"}, true},
		{[]string{"tooverylong"}, false},              // 11 characters
		{[]string{"on-call"}, false},                  // a hyphen: durable names would collide
		{[]string{"read", "a", "b", "c", "d"}, false}, // 5 items
		{[]string{"Read"}, false},
		{[]string{"read", "read"}, false},
		{[]string{}, true}, // omitempty: an empty list is absent, which means read
	} {
		p := testAgentProfile(ns, "tiers-"+string(rune('a'+i)), func(p *agentv1alpha1.AgentProfile) { p.Spec.AllowedTiers = tc.tiers })
		p.ResourceVersion, p.Generation = "", 0
		err := c.Create(ctx, &p)
		if tc.ok && err != nil {
			t.Errorf("allowedTiers %v refused: %v", tc.tiers, err)
		}
		if !tc.ok && (err == nil || !strings.Contains(err.Error(), "allowedTiers")) {
			t.Errorf("allowedTiers %v = %v, want a refusal naming allowedTiers", tc.tiers, err)
		}
	}
}

// Each tier's bus identity, profile-<name>-<tier>, must fit one 63-character
// label, so the name bound depends on the tiers: 50, or 44 with unattended.
// And a named ServiceAccount is one identity, so it can serve one tier only.
func TestTheAgentProfileCRDBoundsTheNameAndNamedServiceAccountByTier(t *testing.T) {
	c, _ := startSharedEnvtest(t)
	ctx := context.Background()
	ns := uniqueEnvtestNamespace(sharedProfileTierBoundsNamespacePrefix)
	createSharedNamespace(t, ctx, c, ns)
	both := []string{"read", "unattended"}
	for _, tc := range []struct {
		name  string
		tiers []string
		sa    string
		want  string // "" admits; otherwise a substring of the refusal
	}{
		{strings.Repeat("a", 50), nil, "", ""},
		{strings.Repeat("b", 51), nil, "", "too long for its tiers"},
		{strings.Repeat("c", 50), []string{"read"}, "", ""},
		{strings.Repeat("d", 44), both, "", ""},
		{strings.Repeat("e", 45), both, "", "too long for its tiers"},
		{strings.Repeat("f", 45), []string{"unattended"}, "", "too long for its tiers"},
		{"named-one", []string{"unattended"}, "mine", ""},
		{"named-default", nil, "mine", ""},
		{"named-two", both, "mine", "can serve only one tier"},
	} {
		p := testAgentProfile(ns, tc.name, func(p *agentv1alpha1.AgentProfile) {
			p.Spec.AllowedTiers = tc.tiers
			p.Spec.Identity.ServiceAccountName = tc.sa
		})
		p.ResourceVersion, p.Generation, p.UID = "", 0, ""
		err := c.Create(ctx, &p)
		switch {
		case tc.want == "" && err != nil:
			t.Errorf("%s (%d chars, tiers %v, serviceAccountName %q) refused: %v", tc.name, len(tc.name), tc.tiers, tc.sa, err)
		case tc.want != "" && (err == nil || !strings.Contains(err.Error(), tc.want)):
			t.Errorf("%s (%d chars, tiers %v, serviceAccountName %q) = %v, want a refusal saying %q", tc.name, len(tc.name), tc.tiers, tc.sa, err, tc.want)
		}
	}
}

// LiteLLM admits the profile namespace only once that namespace's fence is
// in place, at its own apply site.
func TestLiteLLMAdmitsProfilePodsOnlyWhenTheyAreFenced(t *testing.T) {
	c, scheme := startSharedEnvtest(t)
	ctx := context.Background()
	agent := newSharedProfileAgent()
	createSharedNamespace(t, ctx, c, agent.Namespace)
	labels := map[string]string{"app": "litellm"}
	if err := c.Create(ctx, &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: litellmDeploymentName, Namespace: agent.Namespace},
		Spec: appsv1.DeploymentSpec{
			Selector: &metav1.LabelSelector{MatchLabels: labels},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: labels},
				Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "litellm", Image: "litellm:1"}}},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	profile := netpolProfile{Generated: true, DNSClusterIPs: []string{"10.96.0.10"}}
	admitted := func() bool {
		t.Helper()
		if err := r.reconcileLiteLLMNetworkPolicy(ctx, agent, profile); err != nil {
			t.Fatalf("LiteLLM policy: %v", err)
		}
		var np networkingv1.NetworkPolicy
		if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: litellmNetworkPolicyName}, &np); err != nil {
			t.Fatalf("the LiteLLM policy: %v", err)
		}
		for _, rule := range np.Spec.Ingress {
			for _, peer := range rule.From {
				if peer.NamespaceSelector != nil && peer.NamespaceSelector.MatchLabels[corev1.LabelMetadataName] == profileNamespaceName(agent) {
					return true
				}
			}
		}
		return false
	}
	if admitted() {
		t.Error("LiteLLM admits the profile namespace while no fence confines it")
	}
	if err := c.Create(ctx, chartProfileNamespace(agent)); err != nil {
		t.Fatal(err)
	}
	// The state the gate exists for: the namespace is there and marked, and
	// its fence isn't yet (every first next pass, since LiteLLM's policy is
	// applied before the fence pass).
	if admitted() {
		t.Error("LiteLLM admits the profile namespace before its fence is in place")
	}
	if fenced, err := r.reconcileProfileFence(ctx, agent, nil); err != nil || !fenced {
		t.Fatalf("profile fence: %v %v", fenced, err)
	}
	if !admitted() {
		t.Error("LiteLLM does not admit the profile namespace once its fence is in place")
	}
}

// chartProfileNamespace is the profile namespace as the chart makes it.
func chartProfileNamespace(agent *agentv1alpha1.PlatformAgent) *corev1.Namespace {
	return &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{
		Name:        profileNamespaceName(agent),
		Labels:      map[string]string{profileNamespaceComponentLabel: profileNamespaceComponent, labelPartOf: partOfKubeAgents},
		Annotations: map[string]string{helmReleaseNamespaceAnnotation: agent.Namespace},
	}}
}

// A namespace with the profile namespace's name but not the chart's markers
// is treated as absent: no fence, no quota, and the bus doesn't admit it.
func TestAnUnmarkedNamespaceIsNotTheProfileNamespace(t *testing.T) {
	c, scheme := startSharedEnvtest(t)
	ctx := context.Background()
	agent := newSharedProfileAgent()
	for _, ns := range []*corev1.Namespace{
		{ObjectMeta: metav1.ObjectMeta{Name: profileNamespaceName(agent)}},
	} {
		if err := c.Create(ctx, ns); err != nil {
			t.Fatal(err)
		}
	}
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	for _, mark := range []func(*corev1.Namespace){
		func(*corev1.Namespace) {},
		func(ns *corev1.Namespace) {
			ns.Labels = map[string]string{profileNamespaceComponentLabel: profileNamespaceComponent}
		},
		func(ns *corev1.Namespace) {
			ns.Labels = map[string]string{profileNamespaceComponentLabel: profileNamespaceComponent}
			ns.Annotations = map[string]string{helmReleaseNamespaceAnnotation: "some-other-release-ns"}
		},
	} {
		var ns corev1.Namespace
		if err := c.Get(ctx, types.NamespacedName{Name: profileNamespaceName(agent)}, &ns); err != nil {
			t.Fatal(err)
		}
		mark(&ns)
		if err := c.Update(ctx, &ns); err != nil {
			t.Fatal(err)
		}
		fenced, err := r.reconcileProfileFence(ctx, agent, nil)
		if err != nil || fenced {
			t.Errorf("namespace labels %v annotations %v: fenced=%v err=%v, want it treated as absent", ns.Labels, ns.Annotations, fenced, err)
		}
	}
	var np networkingv1.NetworkPolicy
	if err := c.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &np); err == nil {
		t.Error("a fence was rendered into an unmarked namespace")
	}
}

// The delete helpers the deletion uses remove the agent's quota and fence
// from the profile namespace, and leave an object of the same name that
// isn't its.
func TestTheProfileDeleteHelpersTakeOnlyTheAgentsOwn(t *testing.T) {
	c, scheme := startSharedEnvtest(t)
	ctx := context.Background()
	agent := newSharedProfileAgent()
	if err := c.Create(ctx, chartProfileNamespace(agent)); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	if _, err := r.reconcileProfileFence(ctx, agent, nil); err != nil {
		t.Fatal(err)
	}
	// A quota of the agent's name that something else owns.
	foreign := &corev1.ResourceQuota{
		ObjectMeta: metav1.ObjectMeta{Name: profileQuotaName(agent), Namespace: profileNamespaceName(agent)},
		Spec:       corev1.ResourceQuotaSpec{Hard: corev1.ResourceList{corev1.ResourcePods: resource.MustParse("3")}},
	}
	if err := c.Create(ctx, foreign); err != nil {
		t.Fatal(err)
	}
	if err := r.deleteProfileQuota(ctx, agent); err != nil {
		t.Fatalf("delete the quota: %v", err)
	}
	if err := r.deleteProfileFence(ctx, agent); err != nil {
		t.Fatalf("delete the fence: %v", err)
	}
	var np networkingv1.NetworkPolicy
	if err := c.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileNetpolName(agent)}, &np); !apierrors.IsNotFound(err) {
		t.Errorf("the profile fence survived the flip (err %v)", err)
	}
	var q corev1.ResourceQuota
	if err := c.Get(ctx, types.NamespacedName{Namespace: profileNamespaceName(agent), Name: profileQuotaName(agent)}, &q); err != nil {
		t.Errorf("a quota this agent didn't render was deleted: %v", err)
	}
}

// profileFenced trusts a fence only in a marked namespace and only if it's
// this agent's.
func TestProfileFencedChecksTheNamespaceAndTheFencesOwner(t *testing.T) {
	c, scheme := startSharedEnvtest(t)
	ctx := context.Background()
	agent := newSharedProfileAgent()
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	// A fence of the right name, unlabelled, in an unmarked namespace.
	if err := c.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: profileNamespaceName(agent)}}); err != nil {
		t.Fatal(err)
	}
	foreign := buildProfileNetworkPolicy(agent, nil)
	foreign.Labels = nil
	if err := c.Create(ctx, foreign); err != nil {
		t.Fatal(err)
	}
	if fenced, err := r.profileFenced(ctx, agent); err != nil || fenced {
		t.Errorf("unmarked namespace: profileFenced = %v, %v, want false", fenced, err)
	}
	// Mark the namespace; the fence still isn't this agent's.
	var ns corev1.Namespace
	if err := c.Get(ctx, types.NamespacedName{Name: profileNamespaceName(agent)}, &ns); err != nil {
		t.Fatal(err)
	}
	marked := chartProfileNamespace(agent)
	ns.Labels, ns.Annotations = marked.Labels, marked.Annotations
	if err := c.Update(ctx, &ns); err != nil {
		t.Fatal(err)
	}
	if fenced, err := r.profileFenced(ctx, agent); err != nil || fenced {
		t.Errorf("a fence this agent didn't render: profileFenced = %v, %v, want false", fenced, err)
	}
	// The agent's own fence.
	if fenced, err := r.reconcileProfileFence(ctx, agent, nil); err != nil || !fenced {
		t.Fatalf("reconcileProfileFence = %v, %v", fenced, err)
	}
	if fenced, err := r.profileFenced(ctx, agent); err != nil || !fenced {
		t.Errorf("the agent's fence in a marked namespace: profileFenced = %v, %v, want true", fenced, err)
	}
	// The agent's own fence, in a namespace whose markers are then removed.
	if err := c.Get(ctx, types.NamespacedName{Name: profileNamespaceName(agent)}, &ns); err != nil {
		t.Fatal(err)
	}
	ns.Labels, ns.Annotations = nil, nil
	if err := c.Update(ctx, &ns); err != nil {
		t.Fatal(err)
	}
	if fenced, err := r.profileFenced(ctx, agent); err != nil || fenced {
		t.Errorf("the agent's fence in a namespace that lost its markers: profileFenced = %v, %v, want false", fenced, err)
	}
}

// A terminating profile namespace is absent, and a failure confined to the
// profile namespace doesn't cost the agent namespace its fences.
func TestATerminatingProfileNamespaceWithholdsNoOtherFence(t *testing.T) {
	c, scheme := startSharedEnvtest(t)
	ctx := context.Background()
	agent := newSharedProfileAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
	}
	createSharedNamespace(t, ctx, c, agent.Namespace)
	if err := c.Create(ctx, agent); err != nil {
		t.Fatal(err)
	}
	ns := chartProfileNamespace(agent)
	ns.Finalizers = []string{"kubeagents.x-k8s.io/test-pin"}
	if err := c.Create(ctx, ns); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		var live corev1.Namespace
		if err := c.Get(context.Background(), types.NamespacedName{Name: ns.Name}, &live); err == nil && len(live.Finalizers) > 0 {
			live.Finalizers = nil
			_ = c.Update(context.Background(), &live)
		}
	})
	if err := c.Delete(ctx, ns); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: c, Scheme: scheme}
	if exists, err := r.profileNamespaceExists(ctx, agent); err != nil || exists {
		t.Errorf("a terminating profile namespace: exists=%v err=%v, want absent", exists, err)
	}
	if _, fenced, _, err := r.reconcileA2ANetworkFencesNow(ctx, agent); err != nil || fenced {
		t.Fatalf("fences with a terminating profile namespace: fenced=%v err=%v, want unfenced and no error", fenced, err)
	}
	var nats networkingv1.NetworkPolicy
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: buildA2ANATSNetworkPolicy(agent).Name}, &nats); err != nil {
		t.Fatalf("the NATS fence was not applied: %v", err)
	}
	for _, peer := range nats.Spec.Ingress[0].From {
		if peer.NamespaceSelector != nil && peer.NamespaceSelector.MatchLabels[corev1.LabelMetadataName] == profileNamespaceName(agent) {
			t.Error("the NATS fence admits a terminating profile namespace")
		}
	}
}

// A profile-fence write that fails still lets the other fences land, and
// the error comes back after them.
func TestAProfileFenceFailureStillAppliesTheOtherFences(t *testing.T) {
	cfg, scheme := startSharedEnvtestConfig(t)
	c, err := client.NewWithWatch(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	agent := newSharedProfileAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
	}
	createSharedNamespace(t, ctx, c, agent.Namespace)
	if err := c.Create(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if err := c.Create(ctx, chartProfileNamespace(agent)); err != nil {
		t.Fatal(err)
	}
	failing := interceptor.NewClient(c, interceptor.Funcs{
		Patch: func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			if obj.GetNamespace() == profileNamespaceName(agent) {
				return fmt.Errorf("refused in the profile namespace")
			}
			return cl.Patch(ctx, obj, patch, opts...)
		},
	})
	r := &PlatformAgentReconciler{Client: failing, Scheme: scheme}
	if _, fenced, _, err := r.reconcileA2ANetworkFencesNow(ctx, agent); err == nil || fenced {
		t.Fatalf("fences with a failing profile write: fenced=%v err=%v, want unfenced and the error", fenced, err)
	}
	var nats networkingv1.NetworkPolicy
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: buildA2ANATSNetworkPolicy(agent).Name}, &nats); err != nil {
		t.Fatalf("the NATS fence was withheld by a failure in the profile namespace: %v", err)
	}
	for _, peer := range nats.Spec.Ingress[0].From {
		if peer.NamespaceSelector != nil && peer.NamespaceSelector.MatchLabels[corev1.LabelMetadataName] == profileNamespaceName(agent) {
			t.Error("the NATS fence admits the profile namespace though its fence failed to apply")
		}
	}
}

// A refusal confined to the profile namespace doesn't stop the rest of the
// stack rendering, and isn't returned: the console and the session quota
// still land, and the pass goes on to the status writes.
func TestAProfileNamespaceRefusalDoesNotStopTheRender(t *testing.T) {
	cfg, scheme := startSharedEnvtestConfig(t)
	c, err := client.NewWithWatch(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	agent := newSharedProfileAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
	}
	createSharedNamespace(t, ctx, c, agent.Namespace)
	cleanupCalloutClusterRoleBinding(t, c, agent)
	if err := c.Create(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if err := c.Create(ctx, chartProfileNamespace(agent)); err != nil {
		t.Fatal(err)
	}
	refusing := interceptor.NewClient(c, interceptor.Funcs{
		Patch: func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			if obj.GetNamespace() == profileNamespaceName(agent) {
				return fmt.Errorf("refused by a policy in the profile namespace")
			}
			return cl.Patch(ctx, obj, patch, opts...)
		},
	})
	r := &PlatformAgentReconciler{Client: refusing, Scheme: scheme}
	if _, err := r.reconcileA2A(ctx, agent, homeChannelRecord{}); err != nil && strings.Contains(err.Error(), "refused by a policy in the profile namespace") {
		t.Fatalf("reconcileA2A returned the profile namespace's refusal (%v); it is logged, not returned", err)
	}
	var q corev1.ResourceQuota
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aSessionQuotaName(agent)}, &q); err != nil {
		t.Errorf("the session quota, after the fences, was not rendered: %v", err)
	}
	// The MCP server renders after the fences, which the profile namespace's
	// error used to stop. (The provision Job, later on, waits for a serving
	// callout, which envtest never runs.)
	var mcp appsv1.Deployment
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aMCPName(agent)}, &mcp); err != nil {
		t.Errorf("the MCP server, after the fences, was not rendered: %v", err)
	}
}

// LiteLLM's apply site withholds the peer on a profile-namespace read error
// and applies the policy anyway, returning nothing.
func TestLiteLLMWithholdsThePeerOnAProfileReadError(t *testing.T) {
	cfg, scheme := startSharedEnvtestConfig(t)
	c, err := client.NewWithWatch(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	agent := newSharedProfileAgent()
	createSharedNamespace(t, ctx, c, agent.Namespace)
	labels := map[string]string{"app": "litellm"}
	if err := c.Create(ctx, &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: litellmDeploymentName, Namespace: agent.Namespace},
		Spec: appsv1.DeploymentSpec{
			Selector: &metav1.LabelSelector{MatchLabels: labels},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: labels},
				Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: "litellm", Image: "litellm:1"}}},
			},
		},
	}); err != nil {
		t.Fatal(err)
	}
	failing := interceptor.NewClient(c, interceptor.Funcs{
		Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*corev1.Namespace); ok && key.Name == profileNamespaceName(agent) {
				return fmt.Errorf("throttled")
			}
			return cl.Get(ctx, key, obj, opts...)
		},
	})
	r := &PlatformAgentReconciler{Client: failing, Scheme: scheme}
	if err := r.reconcileLiteLLMNetworkPolicy(ctx, agent, netpolProfile{Generated: true, DNSClusterIPs: []string{"10.96.0.10"}}); err != nil {
		t.Fatalf("LiteLLM policy with a failing profile read = %v, want it logged and the policy applied", err)
	}
	var np networkingv1.NetworkPolicy
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: litellmNetworkPolicyName}, &np); err != nil {
		t.Fatalf("the LiteLLM policy was not applied: %v", err)
	}
	for _, rule := range np.Spec.Ingress {
		for _, peer := range rule.From {
			if peer.NamespaceSelector != nil && peer.NamespaceSelector.MatchLabels[corev1.LabelMetadataName] == profileNamespaceName(agent) {
				t.Error("LiteLLM admits the profile namespace though its fence couldn't be read")
			}
		}
	}
}

// The identity map renders a profile's entries only once the profile
// namespace, marked as the chart's, exists: its ServiceAccounts live there,
// and whoever made a namespace of that name must not get them.
func TestTheIdentityMapRendersProfilesOnlyWithTheProfileNamespace(t *testing.T) {
	withOperatorBusPrincipal(t)
	cfg, scheme := startSharedEnvtestConfig(t)
	c, err := client.NewWithWatch(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	agent := newSharedProfileAgent()
	agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
		ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
	}
	createSharedNamespace(t, ctx, c, agent.Namespace)
	cleanupCalloutClusterRoleBinding(t, c, agent)
	if err := c.Create(ctx, agent); err != nil {
		t.Fatal(err)
	}
	p := testAgentProfile(agent.Namespace, "auditor")
	p.ResourceVersion, p.Generation, p.UID = "", 0, ""
	if err := c.Create(ctx, &p); err != nil {
		t.Fatal(err)
	}
	r := &PlatformAgentReconciler{Client: c, APIReader: c, Scheme: scheme}
	mapHas := func() bool {
		t.Helper()
		_, _ = r.reconcileA2A(ctx, agent, homeChannelRecord{})
		var cm corev1.ConfigMap
		if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aAuthMapShardName(agent, 0)}, &cm); err != nil {
			t.Fatalf("the identity map was not rendered: %v", err)
		}
		for _, v := range cm.Data {
			if strings.Contains(v, `"profile-auditor-read"`) {
				return true
			}
		}
		return false
	}
	if mapHas() {
		t.Error("the map renders the profile with no profile namespace")
	}
	if err := c.Create(ctx, chartProfileNamespace(agent)); err != nil {
		t.Fatal(err)
	}
	if !mapHas() {
		t.Error("the map leaves the profile out with the profile namespace in place")
	}

	// A failed read of the namespace returns and leaves the applied map
	// alone: dropping the entries would revoke the profile on a blip.
	failing := interceptor.NewClient(c, interceptor.Funcs{
		Get: func(ctx context.Context, cl client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*corev1.Namespace); ok && key.Name == profileNamespaceName(agent) {
				return fmt.Errorf("the API server timed out")
			}
			return cl.Get(ctx, key, obj, opts...)
		},
	})
	r.APIReader = failing
	if _, err := r.reconcileA2A(ctx, agent, homeChannelRecord{}); err == nil || !strings.Contains(err.Error(), "timed out") {
		t.Errorf("reconcileA2A = %v, want the namespace read's error", err)
	}
	var cm corev1.ConfigMap
	if err := c.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aAuthMapShardName(agent, 0)}, &cm); err != nil {
		t.Fatal(err)
	}
	kept := false
	for _, v := range cm.Data {
		kept = kept || strings.Contains(v, `"profile-auditor-read"`)
	}
	if !kept {
		t.Error("a failed namespace read rewrote the map without the profile")
	}
}

// The dispatcher's intervals are bounded against each other, each absent
// field counting at its default, and the child reserve stays below the
// ceiling.
func TestThePlatformAgentCRDBoundsTheDispatchIntervals(t *testing.T) {
	c, _ := startSharedEnvtest(t)
	ctx := context.Background()
	ns := uniqueEnvtestNamespace(sharedPlatformIntervalsNamespacePrefix)
	createSharedNamespace(t, ctx, c, ns)
	for i, tc := range []struct {
		tuning        agentv1alpha1.ProfileTuning
		want          string // "" admits
		maxInProgress *int
	}{
		{agentv1alpha1.ProfileTuning{}, "", nil},
		{agentv1alpha1.ProfileTuning{LeaseSeconds: ptr.To(60), RenewSeconds: ptr.To(20)}, "", nil},
		{agentv1alpha1.ProfileTuning{LeaseSeconds: ptr.To(59)}, "leaseSeconds must be at least three renewSeconds", nil},
		{agentv1alpha1.ProfileTuning{RenewSeconds: ptr.To(31)}, "leaseSeconds must be at least three renewSeconds", nil},
		// The default grace (60) is short of two renewals of 31.
		{agentv1alpha1.ProfileTuning{RenewSeconds: ptr.To(31), LeaseSeconds: ptr.To(100)}, "restartGraceSeconds must be at least two renewSeconds", nil},
		{agentv1alpha1.ProfileTuning{RenewSeconds: ptr.To(31), LeaseSeconds: ptr.To(100), RestartGraceSeconds: ptr.To(62)}, "", nil},
		{agentv1alpha1.ProfileTuning{RenewSeconds: ptr.To(30), LeaseSeconds: ptr.To(90)}, "", nil},
		{agentv1alpha1.ProfileTuning{Ceiling: ptr.To(4), ChildReserve: ptr.To(3)}, "", nil},
		{agentv1alpha1.ProfileTuning{Ceiling: ptr.To(4), ChildReserve: ptr.To(4)}, "childReserve must be below the profile ceiling", nil},
		// With the ceiling unset, the reserve is held to maxInProgress's default (6).
		{agentv1alpha1.ProfileTuning{ChildReserve: ptr.To(6)}, "childReserve must be below the profile ceiling", nil},
		{agentv1alpha1.ProfileTuning{ChildReserve: ptr.To(5)}, "", nil},
		// With the ceiling unset and maxInProgress set, the reserve is held to it.
		{agentv1alpha1.ProfileTuning{ChildReserve: ptr.To(3)}, "childReserve must be below the profile ceiling", ptr.To(3)},
		{agentv1alpha1.ProfileTuning{ChildReserve: ptr.To(2)}, "", ptr.To(3)},
		// A set ceiling wins over maxInProgress.
		{agentv1alpha1.ProfileTuning{Ceiling: ptr.To(8), ChildReserve: ptr.To(5)}, "", ptr.To(3)},
		// The task deadline cap may only be lowered from 6h.
		{agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(900)}, "", nil},
		{agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(21601)}, "maxTaskDeadlineSeconds", nil},
		{agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(59)}, "maxTaskDeadlineSeconds", nil},
		{agentv1alpha1.ProfileTuning{ScriptReserve: ptr.To(0)}, "", nil},
		{agentv1alpha1.ProfileTuning{ScriptReserve: ptr.To(agentv1alpha1.MaxProfileScriptReserve)}, "", nil},
		{agentv1alpha1.ProfileTuning{ScriptReserve: ptr.To(-1)}, "scriptReserve", nil},
		{agentv1alpha1.ProfileTuning{ScriptReserve: ptr.To(agentv1alpha1.MaxProfileScriptReserve + 1)}, "scriptReserve", nil},
	} {
		agent := a2aTestAgent()
		agent.Name = fmt.Sprintf("agent-%d", i)
		agent.Namespace = ns
		tuning := tc.tuning
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
			Tuning: &agentv1alpha1.TuningSpec{Profiles: &tuning, MaxInProgress: tc.maxInProgress},
		}
		err := c.Create(ctx, agent)
		switch {
		case tc.want == "" && err != nil:
			t.Errorf("case %d (%+v) refused: %v", i, tc.tuning, err)
		case tc.want != "" && (err == nil || !strings.Contains(err.Error(), tc.want)):
			t.Errorf("case %d (%+v) = %v, want a refusal saying %q", i, tc.tuning, err, tc.want)
		}
	}
}

// spec.harness.sessionWorker.type admits core-agent and claude-code (or
// nothing): claude-code stays so an existing install validates on upgrade,
// and antigravity is not selectable until its worker isolation lands.
func TestThePlatformAgentCRDAdmitsOnlyKnownSessionHarnesses(t *testing.T) {
	c, _ := startSharedEnvtest(t)
	ctx := context.Background()
	ns := uniqueEnvtestNamespace(sharedPlatformHarnessNamespacePrefix)
	createSharedNamespace(t, ctx, c, ns)
	for i, tc := range []struct {
		worker *agentv1alpha1.SessionWorkerSpec
		admit  bool
	}{
		{nil, true},
		{&agentv1alpha1.SessionWorkerSpec{}, true},
		{&agentv1alpha1.SessionWorkerSpec{Type: "claude-code"}, true},
		{&agentv1alpha1.SessionWorkerSpec{Type: "core-agent"}, true},
		{&agentv1alpha1.SessionWorkerSpec{Type: "antigravity"}, false},
		{&agentv1alpha1.SessionWorkerSpec{Type: "claude"}, false},
		{&agentv1alpha1.SessionWorkerSpec{Type: "Claude-Code"}, false},
	} {
		agent := a2aTestAgent()
		agent.Name = fmt.Sprintf("agent-%d", i)
		agent.Namespace = ns
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{
			ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
			SessionWorker: tc.worker,
		}
		err := c.Create(ctx, agent)
		if (err == nil) != tc.admit {
			t.Errorf("case %d (%+v): err %v, want admit=%v", i, tc.worker, err, tc.admit)
		}
		if err == nil {
			_ = c.Delete(ctx, agent)
		}
	}
}

// A declared parameter is a lower-case identifier, named once.
func TestTheAgentProfileCRDBoundsItsParameters(t *testing.T) {
	c, _ := startSharedEnvtest(t)
	ctx := context.Background()
	ns := uniqueEnvtestNamespace(sharedProfileParamsNamespacePrefix)
	createSharedNamespace(t, ctx, c, ns)
	p := func(name string) agentv1alpha1.AgentProfileParameter {
		return agentv1alpha1.AgentProfileParameter{Name: name, Required: true}
	}
	for i, tc := range []struct {
		params []agentv1alpha1.AgentProfileParameter
		ok     bool
	}{
		{[]agentv1alpha1.AgentProfileParameter{p("project"), p("location"), p("cluster")}, true},
		{nil, true},
		{[]agentv1alpha1.AgentProfileParameter{p("Project")}, false},
		{[]agentv1alpha1.AgentProfileParameter{p("a-b")}, false},
		{[]agentv1alpha1.AgentProfileParameter{p("project"), p("project")}, false},
	} {
		profile := testAgentProfile(ns, fmt.Sprintf("params-%d", i), func(prof *agentv1alpha1.AgentProfile) { prof.Spec.Parameters = tc.params })
		profile.ResourceVersion, profile.Generation, profile.UID = "", 0, ""
		err := c.Create(ctx, &profile)
		if tc.ok != (err == nil) {
			t.Errorf("parameters %+v: create = %v, want admitted %v", tc.params, err, tc.ok)
		}
	}
}
