package controller

// Deleting a PlatformAgent leaves nothing of its own behind.
//
// Every object the operator creates for an agent must go when the agent goes:
// either it carries an owner reference the garbage collector follows back to
// the CR, or handleDeletion removes it. Anything else outlives the install, and
// the next install on the cluster inherits it (a retained volume holding the
// last agent's state, a cluster-scoped object naming a gone namespace).
//
// The test renders a next-mode install to the point its bus is provisioned,
// stands in for the two controllers the fake client lacks that matter here
// (the StatefulSet controller, which stamps out claim-template PVCs with no
// owner reference, and the garbage collector), deletes the CR, reconciles it
// until the finalizer comes off, and lists every kind the scheme knows for
// what survived. An object this rig renders that neither path covers fails it.
//
// Scope, and what it does not see:
//   - One next-mode agent with no AgentProfiles, so profile-namespace objects
//     are not rendered; kube_proxy_profiles_test.go and
//     credential_proxy_pod_read_test.go cover their deletion kind by kind.
//   - Only kinds in setupScheme (client-go's and this API group's). Objects
//     the operator writes as unstructured, such as FQDNNetworkPolicy, are not
//     created by the fake client and so not inventoried.
//   - Claims are stamped for the current replica count, not for ordinals a
//     scale-down left behind; the bus reap's own tests cover those.
//   - The fake client deletes at once, so foreground deletion and its requeue
//     are not exercised.

import (
	"context"
	"fmt"
	"sort"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// teardownKnownLeaks are objects deleting the agent is known to leave behind,
// keyed as teardownKey prints them. Each one must still leak, so a fix that
// lands without removing its entry fails the test too.
var teardownKnownLeaks = map[string]string{
	// The shell sandbox's two claims, its data and its sshd host keys. Its
	// StatefulSet keeps them on deletion (WhenDeleted: Retain), their templates
	// carry no instance label, and handleDeletion reaps only the bus's claims.
	// On the CI path, hack/ci-teardown.sh (Step 7) and hack/ci-deploy.sh
	// (delete_orphaned_shell_sandbox_claims) delete them by name, as they do the
	// bus's claims (tests/test_ci_shell_sandbox_claims.py). Reaping them in the
	// operator on every uninstall is a separate question, set aside in #1730.
	"PersistentVolumeClaim/test-ns/" + shellSandboxDataClaimName(a2aTestAgent()):                                        "shell sandbox data claim (#1730)",
	"PersistentVolumeClaim/test-ns/" + fmt.Sprintf("%s-%s-0", shellSandboxSshdVolume, shellSandboxName(a2aTestAgent())): "shell sandbox sshd host-key claim (#1730)",
}

func TestDeletingTheAgentLeavesNothingOfItsOwnBehind(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	agent.UID = types.UID("teardown-agent-uid")
	r, cl, req := a2aGateTestReconciler(t, agent)
	scheme := r.Scheme

	seeded := teardownInventory(t, ctx, cl, scheme)

	// Render the install as settledA2AInstall does: the gateway let through
	// and the bus provisioned, so the whole next-mode stack exists.
	for i := 0; i < 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	letTheGatewayThrough(t, ctx, cl, r, req, agent)
	completeTheProvisionJob(t, ctx, cl, agent)
	for i := 0; i < 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile after provisioning %d: %v", i+1, err)
		}
	}
	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, stored); err != nil {
		t.Fatal(err)
	}
	if !busProvisioned(stored) {
		t.Fatal("precondition: the install did not record the bus provisioned")
	}
	stampClaimTemplatePVCs(t, ctx, cl)

	rendered := teardownInventory(t, ctx, cl, scheme)
	for _, want := range []string{
		"StatefulSet.apps/test-ns/" + a2aNATSName(agent),
		"StatefulSet.apps/test-ns/" + shellSandboxName(agent),
		"PersistentVolumeClaim/test-ns/" + a2aNATSDataClaimName(agent, 0),
	} {
		if _, ok := rendered[want]; !ok {
			t.Fatalf("precondition: %s was not rendered, so the test would pass on its absence", want)
		}
	}

	// Delete the CR and reconcile until the finalizer comes off.
	if err := cl.Delete(ctx, stored); err != nil {
		t.Fatal(err)
	}
	gone := false
	for i := 0; i < 20 && !gone; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile during deletion %d: %v", i+1, err)
		}
		gone = apierrors.IsNotFound(cl.Get(ctx, req.NamespacedName, &agentv1alpha1.PlatformAgent{}))
	}
	if !gone {
		t.Fatal("the agent's finalizer never came off")
	}
	collectGarbage(t, ctx, cl, scheme)

	left := teardownInventory(t, ctx, cl, scheme)
	var leaks []string
	for key := range left {
		if _, ok := seeded[key]; ok {
			continue // the test put it there, not the operator
		}
		if _, ok := teardownKnownLeaks[key]; ok {
			continue
		}
		leaks = append(leaks, key)
	}
	sort.Strings(leaks)
	for _, key := range leaks {
		t.Errorf("deleting the agent left %s behind: neither the garbage collector (no owner reference it can follow to the CR) nor handleDeletion removes it", key)
	}
	for key, what := range teardownKnownLeaks {
		if _, ok := left[key]; !ok {
			t.Errorf("%s (%s) no longer survives deletion; remove it from teardownKnownLeaks", key, what)
		}
	}
}

// teardownKey names an object by kind (qualified by its group outside the
// core group, so two groups' kinds of one name never collide), namespace and
// name.
func teardownKey(gvk schema.GroupVersionKind, obj client.Object) string {
	kind := gvk.Kind
	if gvk.Group != "" {
		kind += "." + gvk.Group
	}
	return fmt.Sprintf("%s/%s/%s", kind, obj.GetNamespace(), obj.GetName())
}

// teardownMustList are kinds a leak is most likely to be, so the inventory
// fails rather than goes blind if one of them stops listing.
var teardownMustList = []string{
	"PersistentVolumeClaim", "Secret", "ConfigMap", "Service", "ServiceAccount",
	"StatefulSet.apps", "Deployment.apps", "Role.rbac.authorization.k8s.io",
	"RoleBinding.rbac.authorization.k8s.io", "ClusterRole.rbac.authorization.k8s.io",
	"ClusterRoleBinding.rbac.authorization.k8s.io", "NetworkPolicy.networking.k8s.io",
}

// teardownInventory lists every object of every kind the scheme can list,
// in every namespace, keyed by teardownKey.
func teardownInventory(t *testing.T, ctx context.Context, cl client.Client, scheme *runtime.Scheme) map[string]client.Object {
	t.Helper()
	out := map[string]client.Object{}
	listed := map[string]bool{}
	for gvk := range scheme.AllKnownTypes() {
		if gvk.Version == runtime.APIVersionInternal || !strings.HasSuffix(gvk.Kind, "List") {
			continue
		}
		itemGVK := gvk.GroupVersion().WithKind(strings.TrimSuffix(gvk.Kind, "List"))
		if !scheme.Recognizes(itemGVK) {
			continue
		}
		obj, err := scheme.New(gvk)
		if err != nil {
			continue
		}
		list, ok := obj.(client.ObjectList)
		if !ok {
			continue
		}
		if err := cl.List(ctx, list); err != nil {
			continue // not a listable resource in the fake client (options, reviews)
		}
		listed[strings.SplitN(teardownKey(itemGVK, &metav1.PartialObjectMetadata{}), "/", 2)[0]] = true
		items, err := meta.ExtractList(list)
		if err != nil {
			t.Fatalf("extract %s: %v", gvk, err)
		}
		for _, item := range items {
			o, ok := item.(client.Object)
			if !ok {
				continue
			}
			o.GetObjectKind().SetGroupVersionKind(itemGVK)
			out[teardownKey(itemGVK, o)] = o
		}
	}
	for _, kind := range teardownMustList {
		if !listed[kind] {
			t.Fatalf("the inventory could not list %s, so a leak of one would pass", kind)
		}
	}
	return out
}

// stampClaimTemplatePVCs does what the StatefulSet controller does for each
// claim template: one claim per ordinal, named <template>-<set>-<ordinal>,
// carrying the set's selector labels and the template's. The claim gets an owner reference to the set
// only under a WhenDeleted: Delete retention policy; otherwise it has none, which
// is why a template claim outlives its set unless something reaps it.
func stampClaimTemplatePVCs(t *testing.T, ctx context.Context, cl client.Client) {
	t.Helper()
	sets := &appsv1.StatefulSetList{}
	if err := cl.List(ctx, sets); err != nil {
		t.Fatal(err)
	}
	for _, sts := range sets.Items {
		replicas := int32(1)
		if sts.Spec.Replicas != nil {
			replicas = *sts.Spec.Replicas
		}
		deleteWithSet := sts.Spec.PersistentVolumeClaimRetentionPolicy != nil &&
			sts.Spec.PersistentVolumeClaimRetentionPolicy.WhenDeleted == appsv1.DeletePersistentVolumeClaimRetentionPolicyType
		for _, tmpl := range sts.Spec.VolumeClaimTemplates {
			labels := map[string]string{}
			if sts.Spec.Selector != nil {
				for k, v := range sts.Spec.Selector.MatchLabels {
					labels[k] = v
				}
			}
			for k, v := range tmpl.Labels {
				labels[k] = v
			}
			for ordinal := int32(0); ordinal < replicas; ordinal++ {
				pvc := &corev1.PersistentVolumeClaim{
					ObjectMeta: metav1.ObjectMeta{
						Name:      fmt.Sprintf("%s-%s-%d", tmpl.Name, sts.Name, ordinal),
						Namespace: sts.Namespace,
						Labels:    labels,
					},
					Spec: tmpl.Spec,
				}
				if deleteWithSet {
					pvc.OwnerReferences = []metav1.OwnerReference{{
						APIVersion: "apps/v1", Kind: "StatefulSet", Name: sts.Name, UID: sts.UID,
					}}
				}
				if err := cl.Create(ctx, pvc); err != nil && !apierrors.IsAlreadyExists(err) {
					t.Fatalf("stamp %s/%s: %v", pvc.Namespace, pvc.Name, err)
				}
			}
		}
	}
}

// collectGarbage does what the garbage collector does with owner references:
// an object whose every owner is gone is deleted, repeatedly, until nothing
// more goes. Owners are matched by group, kind, namespace and name, since the
// fake client does not stamp a UID on every write path. A namespaced owner is
// looked up in the dependent's namespace and a cluster-scoped one in none. A
// cluster-scoped dependent naming a namespaced owner is an unresolvable
// reference, which the real collector never acts on (it only records an
// OwnerRefInvalidNamespace event), so it is kept here too and shows as a leak.
// An object already being deleted (held by a finalizer) is left to finish.
func collectGarbage(t *testing.T, ctx context.Context, cl client.Client, scheme *runtime.Scheme) {
	t.Helper()
	for pass := 0; pass < 10; pass++ {
		objs := teardownInventory(t, ctx, cl, scheme)
		present := map[string]bool{}
		for _, o := range objs {
			gvk := o.GetObjectKind().GroupVersionKind()
			present[ownerKey(gvk.Group, gvk.Kind, o.GetNamespace(), o.GetName())] = true
		}
		deleted := 0
		for _, o := range objs {
			refs := o.GetOwnerReferences()
			if len(refs) == 0 || o.GetDeletionTimestamp() != nil {
				continue
			}
			alive := false
			for _, ref := range refs {
				gv, err := schema.ParseGroupVersion(ref.APIVersion)
				if err != nil {
					t.Fatalf("owner reference on %s/%s: %v", o.GetNamespace(), o.GetName(), err)
				}
				namespaced, known := teardownOwnerNamespaced(cl, gv, ref.Kind)
				if !known {
					alive = true // an owner kind the collector can't resolve: it acts on nothing
					break
				}
				namespace := ""
				if namespaced {
					if o.GetNamespace() == "" {
						alive = true // unresolvable: never collected
						break
					}
					namespace = o.GetNamespace()
				}
				if present[ownerKey(gv.Group, ref.Kind, namespace, ref.Name)] {
					alive = true
					break
				}
			}
			if !alive {
				if err := cl.Delete(ctx, o); client.IgnoreNotFound(err) != nil {
					t.Fatalf("collect %s/%s: %v", o.GetNamespace(), o.GetName(), err)
				}
				deleted++
			}
		}
		if deleted == 0 {
			return
		}
	}
	t.Fatal("garbage collection did not settle in 10 passes")
}

// teardownOwnerNamespaced says whether an owner kind is namespaced, and whether
// that is known. The fake client's RESTMapper holds client-go's kinds but not
// this API group's, and every kind in this group is namespaced (none carries
// a kubebuilder scope=Cluster marker).
func teardownOwnerNamespaced(cl client.Client, gv schema.GroupVersion, kind string) (namespaced, known bool) {
	if mapping, err := cl.RESTMapper().RESTMapping(schema.GroupKind{Group: gv.Group, Kind: kind}, gv.Version); err == nil {
		return mapping.Scope.Name() == meta.RESTScopeNameNamespace, true
	}
	if gv.Group == agentv1alpha1.GroupVersion.Group {
		return true, true
	}
	return false, false
}

func ownerKey(group, kind, namespace, name string) string {
	return group + "/" + kind + "/" + namespace + "/" + name
}
