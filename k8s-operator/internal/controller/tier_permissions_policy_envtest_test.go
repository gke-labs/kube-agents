package controller

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	tierPermissionsNamespace = "kubeagents-system"
	// tierPermissionsRefusal is a part of the policy's message that no other
	// refusal of the API server has.
	tierPermissionsRefusal = "needs the escalate verb on clusterroles"
	// tierPermissionsWriter can write tiers (RBAC) but not escalate roles.
	tierPermissionsWriter = "tier-writer"
	// tierPermissionsEscalator can write tiers and escalate clusterroles.
	tierPermissionsEscalator = "tier-escalator"
	// The policy takes a moment to be enforced after it's stored. The limit is
	// a far backstop for a policy that is never enforced, not a measure.
	tierPermissionsActivation = 30 * time.Second
	tierPermissionsPoll       = 250 * time.Millisecond
)

var tierPermissionsPolicyFile = filepath.Join("..", "..", "config", "admission", "tier-permissions-policy.yaml")

// readTierRule is a rule the CRD accepts: read verbs on named resources.
func readTierRule() agentv1alpha1.TierRule {
	return agentv1alpha1.TierRule{
		APIGroups: []string{"", "apps"},
		Resources: []string{"pods", "pods/log", "deployments"},
		Verbs:     []string{"get", "list", "watch"},
	}
}

func tierWithRules(name string, rules ...agentv1alpha1.TierRule) *agentv1alpha1.Tier {
	t := &agentv1alpha1.Tier{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: tierPermissionsNamespace},
		Spec:       agentv1alpha1.TierSpec{Mode: agentv1alpha1.TierModeInteractive},
	}
	if rules != nil {
		t.Spec.Permissions = &agentv1alpha1.TierPermissions{Kubernetes: &agentv1alpha1.TierKubernetesPermissions{Rules: rules}}
	}
	return t
}

// tierPermissionsIdentities starts an API server with the install namespace
// and two ServiceAccounts that may write tiers: one also holds escalate on
// clusterroles. It returns the admin client and one client per account.
func tierPermissionsIdentities(t *testing.T) (context.Context, client.Client, map[string]client.Client) {
	t.Helper()
	cfg, scheme := startEnvtestConfig(t)
	admin, err := client.New(cfg, client.Options{Scheme: scheme})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	ns := tierPermissionsNamespace
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}})
	clients := map[string]client.Client{}
	for _, sa := range []string{tierPermissionsWriter, tierPermissionsEscalator} {
		mustCreate(ctx, t, admin, &corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: sa, Namespace: ns}})
		clients[sa] = impersonatedClientWith(t, cfg, scheme, ns, sa)
	}
	mustCreate(ctx, t, admin, &rbacv1.ClusterRole{
		ObjectMeta: metav1.ObjectMeta{Name: "tier-writers"},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{agentv1alpha1.GroupVersion.Group}, Resources: []string{"tiers"},
			Verbs: []string{"get", "create", "update", "patch", "delete"},
		}},
	})
	mustCreate(ctx, t, admin, &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "tier-writers"},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "tier-writers"},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: tierPermissionsWriter, Namespace: ns},
			{Kind: "ServiceAccount", Name: tierPermissionsEscalator, Namespace: ns},
		},
	})
	mustCreate(ctx, t, admin, &rbacv1.ClusterRole{
		ObjectMeta: metav1.ObjectMeta{Name: "clusterrole-escalate"},
		Rules: []rbacv1.PolicyRule{{
			APIGroups: []string{rbacv1.GroupName}, Resources: []string{"clusterroles"}, Verbs: []string{"escalate"},
		}},
	})
	mustCreate(ctx, t, admin, &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "clusterrole-escalate"},
		RoleRef:    rbacv1.RoleRef{APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: "clusterrole-escalate"},
		Subjects:   []rbacv1.Subject{{Kind: "ServiceAccount", Name: tierPermissionsEscalator, Namespace: ns}},
	})
	return ctx, admin, clients
}

// awaitTierPermissionsPolicy returns once the writer's create of a tier with
// permissions is refused with the policy's message.
func awaitTierPermissionsPolicy(ctx context.Context, t *testing.T, admin, writer client.Client) {
	t.Helper()
	deadline := time.Now().Add(tierPermissionsActivation)
	for {
		err := writer.Create(ctx, tierWithRules("probe", readTierRule()))
		if err != nil && strings.Contains(err.Error(), tierPermissionsRefusal) {
			return
		}
		if err == nil {
			_ = admin.Delete(ctx, tierWithRules("probe"))
		}
		if time.Now().After(deadline) {
			t.Fatalf("the policy was not enforced within %s (last create: %v)", tierPermissionsActivation, err)
		}
		time.Sleep(tierPermissionsPoll)
	}
}

// TestTheTierCRDHoldsPermissionsToReadRules: the CRD's own validation, with
// no policy applied, takes a read rule and refuses each rule outside the
// phase-one limits.
func TestTheTierCRDHoldsPermissionsToReadRules(t *testing.T) {
	ctx, admin, _ := tierPermissionsIdentities(t)
	if err := admin.Create(ctx, tierWithRules("reader", readTierRule())); err != nil {
		t.Fatalf("a tier with a read rule: %v", err)
	}
	if err := admin.Create(ctx, tierWithRules("plain")); err != nil {
		t.Fatalf("a tier with no permissions: %v", err)
	}
	for _, tc := range []struct {
		name string
		edit func(*agentv1alpha1.TierRule)
		want string
	}{
		{"a write verb", func(r *agentv1alpha1.TierRule) { r.Verbs = []string{"get", "delete"} }, "Unsupported value"},
		{"the escalate verb", func(r *agentv1alpha1.TierRule) { r.Verbs = []string{"escalate"} }, "Unsupported value"},
		{"a wildcard verb", func(r *agentv1alpha1.TierRule) { r.Verbs = []string{"*"} }, "Unsupported value"},
		{"a wildcard resource", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"*"} }, "may not use *"},
		{"a wildcard subresource", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"pods/*"} }, "may not use *"},
		{"a wildcard group", func(r *agentv1alpha1.TierRule) { r.APIGroups = []string{"*"} }, "may not use *"},
		{"a wildcard group suffix", func(r *agentv1alpha1.TierRule) { r.APIGroups = []string{"*.k8s.io"} }, "may not use *"},
		{"every resource's log", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"*/log"} }, "may not use *"},
		{"every resource's proxy", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"*/proxy"} }, "may not use *"},
		{"a node's proxy", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"nodes/proxy"} }, "proxy, exec, attach or portforward"},
		{"a pod's exec", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"pods/exec"} }, "proxy, exec, attach or portforward"},
		{"a pod's attach", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"pods/attach"} }, "proxy, exec, attach or portforward"},
		{"a pod's portforward", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"pods/portforward"} }, "proxy, exec, attach or portforward"},
		{"a service's proxy", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"services/proxy"} }, "proxy, exec, attach or portforward"},
		{"a node's log", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"nodes/log"} }, "node subresource"},
		{"a node's stats", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"nodes", "nodes/stats"} }, "node subresource"},
		{"a node's configz", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"nodes/configz"} }, "node subresource"},
		{"Secrets", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"pods", "secrets"} }, "may not read Secrets"},
		{"Secrets beside another group", func(r *agentv1alpha1.TierRule) {
			r.APIGroups, r.Resources = []string{"apps", ""}, []string{"secrets"}
		}, "may not read Secrets"},
		{"a Secret subresource", func(r *agentv1alpha1.TierRule) { r.Resources = []string{"secrets/status"} }, "may not read Secrets"},
		{"an upper-case verb", func(r *agentv1alpha1.TierRule) { r.Verbs = []string{"GET"} }, "Unsupported value"},
		{"no verbs", func(r *agentv1alpha1.TierRule) { r.Verbs = nil }, "verbs"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := readTierRule()
			tc.edit(&r)
			err := admin.Create(ctx, tierWithRules("refused", r))
			if err == nil {
				_ = admin.Delete(ctx, tierWithRules("refused"))
				t.Fatalf("a tier rule with %s was stored", tc.name)
			}
			if !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("refused with %v, want it to say %q", err, tc.want)
			}
		})
	}
	// An empty permissions block means something other than an absent one.
	empty := &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": agentv1alpha1.GroupVersion.String(), "kind": "Tier",
		"metadata": map[string]any{"name": "empty", "namespace": tierPermissionsNamespace},
		"spec":     map[string]any{"mode": agentv1alpha1.TierModeInteractive, "permissions": map[string]any{}},
	}}
	if err := admin.Create(ctx, empty); err == nil || !strings.Contains(err.Error(), "kubernetes") {
		t.Fatalf("a tier with an empty permissions block = %v, want refused for its missing kubernetes", err)
	}
	// A Secret in another group is a different resource.
	other := readTierRule()
	other.APIGroups, other.Resources = []string{"example.com"}, []string{"secrets"}
	if err := admin.Create(ctx, tierWithRules("othersecrets", other)); err != nil {
		t.Fatalf("a rule for example.com's secrets resource: %v", err)
	}
}

// TestSettingATiersPermissionsNeedsEscalate: with the policy applied, only a
// writer who may escalate clusterroles can set, change or remove permissions,
// or delete a tier that has them.
// A tier created without them, and a change that leaves them as they were,
// need no escalate.
func TestSettingATiersPermissionsNeedsEscalate(t *testing.T) {
	ctx, admin, clients := tierPermissionsIdentities(t)
	writer, escalator := clients[tierPermissionsWriter], clients[tierPermissionsEscalator]
	applyAdmissionPolicyFile(ctx, t, admin, tierPermissionsPolicyFile)
	awaitTierPermissionsPolicy(ctx, t, admin, writer)

	if err := writer.Create(ctx, tierWithRules("plain")); err != nil {
		t.Fatalf("the writer creating a tier with no permissions: %v", err)
	}
	if err := escalator.Create(ctx, tierWithRules("reader", readTierRule())); err != nil {
		t.Fatalf("the escalator creating a tier with permissions: %v", err)
	}

	get := func(name string) *agentv1alpha1.Tier {
		var tier agentv1alpha1.Tier
		if err := admin.Get(ctx, client.ObjectKey{Namespace: tierPermissionsNamespace, Name: name}, &tier); err != nil {
			t.Fatal(err)
		}
		return &tier
	}
	// A change that leaves the permissions as they were.
	tier := get("reader")
	tier.Spec.WriteMode = agentv1alpha1.TierWriteModeNone
	if err := writer.Update(ctx, tier); err != nil {
		t.Fatalf("the writer changing writeMode only: %v", err)
	}
	// Changing them, adding them, as the writer: refused.
	tier = get("reader")
	tier.Spec.Permissions.Kubernetes.Rules[0].Resources = []string{"pods", "events"}
	if err := writer.Update(ctx, tier); err == nil || !strings.Contains(err.Error(), tierPermissionsRefusal) {
		t.Fatalf("the writer changing permissions = %v, want the policy's refusal", err)
	}
	tier = get("plain")
	tier.Spec.Permissions = tierWithRules("x", readTierRule()).Spec.Permissions
	if err := writer.Update(ctx, tier); err == nil || !strings.Contains(err.Error(), tierPermissionsRefusal) {
		t.Fatalf("the writer adding permissions = %v, want the policy's refusal", err)
	}
	// The same change as the escalator, and as an admin: taken.
	if err := escalator.Update(ctx, tier); err != nil {
		t.Fatalf("the escalator adding permissions: %v", err)
	}
	tier = get("reader")
	tier.Spec.Permissions.Kubernetes.Rules[0].Resources = []string{"pods", "events"}
	if err := admin.Update(ctx, tier); err != nil {
		t.Fatalf("an admin changing permissions: %v", err)
	}
	// Adding rules by a merge patch, as the writer: refused the same way.
	patch := []byte(`{"spec":{"permissions":{"kubernetes":{"rules":[{"apiGroups":[""],"resources":["events"],"verbs":["list"]}]}}}}`)
	if err := writer.Patch(ctx, get("plain"), client.RawPatch(types.MergePatchType, patch)); err == nil || !strings.Contains(err.Error(), tierPermissionsRefusal) {
		t.Fatalf("the writer adding rules by merge patch = %v, want the policy's refusal", err)
	}
	// Removing them, as the writer: refused, since a tier without permissions
	// falls back to the default read policy, which can be wider.
	tier = get("reader")
	tier.Spec.Permissions = nil
	if err := writer.Update(ctx, tier); err == nil || !strings.Contains(err.Error(), tierPermissionsRefusal) {
		t.Fatalf("the writer removing permissions = %v, want the policy's refusal", err)
	}
	if err := escalator.Update(ctx, tier); err != nil {
		t.Fatalf("the escalator removing permissions: %v", err)
	}
	// Deleting a tier that has permissions, as the writer: refused, since
	// creating it again without them would be a removal. A tier without
	// permissions deletes as before.
	if err := escalator.Create(ctx, tierWithRules("held", readTierRule())); err != nil {
		t.Fatalf("the escalator creating a tier with permissions: %v", err)
	}
	if err := writer.Delete(ctx, tierWithRules("held")); err == nil || !strings.Contains(err.Error(), tierPermissionsRefusal) {
		t.Fatalf("the writer deleting a tier with permissions = %v, want the policy's refusal", err)
	}
	if err := writer.Delete(ctx, tierWithRules("reader")); err != nil {
		t.Fatalf("the writer deleting a tier without permissions: %v", err)
	}
	if err := escalator.Delete(ctx, tierWithRules("held")); err != nil {
		t.Fatalf("the escalator deleting a tier with permissions: %v", err)
	}
	// In a namespace being deleted, the writer's delete is taken: nothing can
	// be created there again, and the namespace controller, which holds no
	// escalate, has to be able to empty it. (The envtest runs no namespace
	// controller, so the namespace stays Terminating.)
	going := "tier-permissions-going"
	mustCreate(ctx, t, admin, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: going}})
	doomed := tierWithRules("doomed", readTierRule())
	doomed.Namespace = going
	if err := escalator.Create(ctx, doomed); err != nil {
		t.Fatalf("the escalator creating a tier with permissions: %v", err)
	}
	if err := writer.Delete(ctx, doomed.DeepCopy()); err == nil || !strings.Contains(err.Error(), tierPermissionsRefusal) {
		t.Fatalf("the writer deleting a tier with permissions in a live namespace = %v, want the policy's refusal", err)
	}
	if err := admin.Delete(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: going}}); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(tierPermissionsActivation)
	for {
		err := writer.Delete(ctx, doomed.DeepCopy())
		if err == nil {
			break
		}
		if !strings.Contains(err.Error(), tierPermissionsRefusal) || time.Now().After(deadline) {
			t.Fatalf("the writer deleting a tier with permissions in a namespace being deleted: %v", err)
		}
		time.Sleep(tierPermissionsPoll)
	}
}
