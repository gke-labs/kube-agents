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
	"encoding/json"
	stderrors "errors"
	"fmt"
	"reflect"
	"slices"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/go-logr/logr"
	"github.com/go-logr/logr/funcr"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	nodev1 "k8s.io/api/node/v1"
	policyv1 "k8s.io/api/policy/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	utilruntime "k8s.io/apimachinery/pkg/util/runtime"
	"k8s.io/apimachinery/pkg/util/validation/field"
	"k8s.io/apimachinery/pkg/version"
	"k8s.io/client-go/discovery"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/yaml"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func setupScheme() *runtime.Scheme {
	scheme := runtime.NewScheme()
	utilruntime.Must(clientgoscheme.AddToScheme(scheme))
	utilruntime.Must(agentv1alpha1.AddToScheme(scheme))
	return scheme
}

func defaultTestNetpolProfile() netpolProfile {
	return netpolProfile{
		Generated:            true,
		DNSClusterIPs:        []string{defaultDNSClusterIP},
		DNSSource:            netpolSourceDefault,
		MetadataDaemonIP:     metadataDaemonIP,
		MetadataDaemonPort:   metadataDaemonDefaultPort,
		MetadataDaemonSource: netpolSourceDefault,
	}
}

// ssaApplyInterceptor is the shorter name the credential-broker tests use for
// the fake client's Server-Side Apply support. One aliases the other.
func ssaApplyInterceptor() interceptor.Funcs { return fakeServerSideApplyInterceptors() }

// fakeServerSideApplyInterceptors returns interceptor.Funcs to handle Server-Side Apply (SSA) in the controller-runtime fake client.
func fakeServerSideApplyInterceptors() interceptor.Funcs {
	return interceptor.Funcs{
		Patch: func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			if patch.Type() == types.ApplyPatchType {
				key := client.ObjectKeyFromObject(obj)
				existing := obj.DeepCopyObject().(client.Object)
				err := cl.Get(ctx, key, existing)
				if err != nil {
					if errors.IsNotFound(err) {
						return cl.Create(ctx, obj)
					}
					return err
				}
				obj.SetResourceVersion(existing.GetResourceVersion())
				return cl.Update(ctx, obj)
			}
			return cl.Patch(ctx, obj, patch, opts...)
		},
	}
}

func TestPlatformAgentReconciler_Reconcile(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{},
	}

	// Create a fake client with the PlatformAgent
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	req := ctrl.Request{
		NamespacedName: types.NamespacedName{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	ctx := context.Background()

	// 1st Reconcile: Adds the finalizer
	_, err := r.Reconcile(ctx, req)
	if err != nil {
		t.Fatalf("Reconcile 1 failed: %v", err)
	}

	// Fetch agent to verify finalizer is added
	updatedAgent := &agentv1alpha1.PlatformAgent{}
	err = cl.Get(ctx, req.NamespacedName, updatedAgent)
	if err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	if !controllerutil.ContainsFinalizer(updatedAgent, platformAgentFinalizer) {
		t.Errorf("expected finalizer %q to be added, but got %v", platformAgentFinalizer, updatedAgent.Finalizers)
	}

	// 2nd Reconcile: creates resources
	_, err = r.Reconcile(ctx, req)
	if err != nil {
		t.Fatalf("Reconcile 2 failed: %v", err)
	}

	// Verify resources were created

	// PVC
	pvc := &corev1.PersistentVolumeClaim{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-data", Namespace: "test-ns"}, pvc); err != nil {
		t.Errorf("failed to get PVC: %v", err)
	} else if len(pvc.OwnerReferences) != 1 || pvc.OwnerReferences[0].Kind != "PlatformAgent" {
		t.Errorf("expected PVC to have OwnerReference to PlatformAgent")
	}

	// ConfigMaps
	configMap := &corev1.ConfigMap{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-config", Namespace: "test-ns"}, configMap); err != nil {
		t.Errorf("failed to get ConfigMap test-agent-config: %v", err)
	} else if len(configMap.OwnerReferences) != 1 || configMap.OwnerReferences[0].Kind != "PlatformAgent" {
		t.Errorf("expected ConfigMap to have OwnerReference to PlatformAgent")
	}

	fluentBitConfigMap := &corev1.ConfigMap{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-fluent-bit-config", Namespace: "test-ns"}, fluentBitConfigMap); err != nil {
		t.Errorf("failed to get ConfigMap test-agent-fluent-bit-config: %v", err)
	} else if len(fluentBitConfigMap.OwnerReferences) != 1 || fluentBitConfigMap.OwnerReferences[0].Kind != "PlatformAgent" {
		t.Errorf("expected FluentBit ConfigMap to have OwnerReference to PlatformAgent")
	}

	settingsConfigMap := &corev1.ConfigMap{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-settings", Namespace: "test-ns"}, settingsConfigMap); err != nil {
		t.Errorf("failed to get ConfigMap test-agent-settings: %v", err)
	} else if len(settingsConfigMap.OwnerReferences) != 1 || settingsConfigMap.OwnerReferences[0].Kind != "PlatformAgent" {
		t.Errorf("expected Settings ConfigMap to have OwnerReference to PlatformAgent")
	}

	// Deployment
	dep := &appsv1.Deployment{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-gateway", Namespace: "test-ns"}, dep); err != nil {
		t.Errorf("failed to get Deployment: %v", err)
	} else {
		if len(dep.OwnerReferences) != 1 || dep.OwnerReferences[0].Kind != "PlatformAgent" {
			t.Errorf("expected Deployment to have OwnerReference to PlatformAgent")
		}
		if len(dep.Spec.Template.Spec.Containers) == 0 || dep.Spec.Template.Spec.Containers[0].Name != "platform-agent" {
			t.Errorf("expected Deployment to have container named 'platform-agent'")
		}
	}
	authC, found := findContainer(dep.Spec.Template.Spec, "agent-api-auth")
	if !found {
		t.Errorf("expected Deployment to contain the agent-API front door")
	} else if authC.RestartPolicy == nil || *authC.RestartPolicy != corev1.ContainerRestartPolicyAlways {
		t.Errorf("the front door must be a native sidecar (restartPolicy: Always) so it binds its ports before the agent container starts")
	}

	// The credential runtime is a Deployment of its own, reconciled alongside.
	brokerDep := &appsv1.Deployment{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-credential-proxy", Namespace: "test-ns"}, brokerDep); err != nil {
		t.Errorf("failed to get the credential broker Deployment: %v", err)
	} else if _, found := findContainer(brokerDep.Spec.Template.Spec, "envoy-credential-proxy"); !found {
		t.Errorf("the broker Deployment does not run the credential runtime")
	}

	// Service
	svc := &corev1.Service{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent", Namespace: "test-ns"}, svc); err != nil {
		t.Errorf("failed to get Service: %v", err)
	} else if len(svc.OwnerReferences) != 1 || svc.OwnerReferences[0].Kind != "PlatformAgent" {
		t.Errorf("expected Service to have OwnerReference to PlatformAgent")
	}

	// NetworkPolicy
	netpol := &networkingv1.NetworkPolicy{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-gateway-netpol", Namespace: "test-ns"}, netpol); err != nil {
		t.Errorf("failed to get NetworkPolicy: %v", err)
	} else if len(netpol.OwnerReferences) != 1 || netpol.OwnerReferences[0].Kind != "PlatformAgent" {
		t.Errorf("expected NetworkPolicy to have OwnerReference to PlatformAgent")
	}

	// RBAC
	minimalRole := &rbacv1.ClusterRole{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "kubeagents:minimal:test-ns:test-agent"}, minimalRole); err != nil {
		t.Errorf("failed to get minimal ClusterRole: %v", err)
	}

	crbMinimal := &rbacv1.ClusterRoleBinding{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "kubeagents:minimal:test-ns:test-agent"}, crbMinimal); err != nil {
		t.Errorf("failed to get ClusterRoleBinding minimal: %v", err)
	}

	localRole := &rbacv1.Role{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: "kubeagents:local:test-ns:test-agent"}, localRole); err != nil {
		t.Errorf("failed to get local Role: %v", err)
	}

	localRoleBinding := &rbacv1.RoleBinding{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: "kubeagents:local:test-ns:test-agent"}, localRoleBinding); err != nil {
		t.Errorf("failed to get local RoleBinding: %v", err)
	}

	// Test Deletion
	err = cl.Delete(ctx, updatedAgent)
	if err != nil {
		t.Fatalf("failed to delete agent: %v", err)
	}

	// Reconcile after deletion timestamp is set. Two passes: the first marks
	// the A2A bus StatefulSet for deletion and requeues so its claims are
	// reaped only once it is gone; the second releases the finalizer.
	for i := range 2 {
		if _, err = r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d on delete failed: %v", i+1, err)
		}
	}

	// Verify agent is deleted completely (because finalizer was removed)
	err = cl.Get(ctx, req.NamespacedName, updatedAgent)
	if err == nil {
		t.Fatalf("expected agent to be deleted, but it still exists")
	} else if !errors.IsNotFound(err) {
		t.Fatalf("expected NotFound error, got: %v", err)
	}

	// Verify cluster-scoped RBAC roles and bindings are deleted by handleDeletion finalizer
	err = cl.Get(ctx, types.NamespacedName{Name: "kubeagents:minimal:test-ns:test-agent"}, minimalRole)
	if err == nil {
		t.Errorf("expected minimal ClusterRole to be deleted")
	}

	err = cl.Get(ctx, types.NamespacedName{Name: "kubeagents:minimal:test-ns:test-agent"}, crbMinimal)
	if err == nil {
		t.Errorf("expected minimal ClusterRoleBinding to be deleted")
	}

	err = cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: "kubeagents:leader:test-ns:test-agent"}, &rbacv1.RoleBinding{})
	if err == nil {
		t.Errorf("expected leader RoleBinding to be deleted")
	}
}

func TestDeleteLegacyCredentialIsolationResources(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns", UID: types.UID("agent-uid")},
	}
	ownerReference := metav1.OwnerReference{
		APIVersion: agentv1alpha1.GroupVersion.String(),
		Kind:       "PlatformAgent",
		Name:       agent.Name,
		UID:        agent.UID,
		Controller: ptr.To(true),
	}
	removed := []client.Object{
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-sandbox", Namespace: "test-ns", OwnerReferences: []metav1.OwnerReference{ownerReference}}},
		&corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-sandbox", Namespace: "test-ns", OwnerReferences: []metav1.OwnerReference{ownerReference}}},
	}
	// The credential proxy's own Deployment and Service carry these names again,
	// so the cleanup has to leave them alone; deleting them tore down the pod the
	// same reconcile had just applied.
	live := []client.Object{
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-credential-proxy", Namespace: "test-ns", OwnerReferences: []metav1.OwnerReference{ownerReference}}},
		&corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-credential-proxy", Namespace: "test-ns", OwnerReferences: []metav1.OwnerReference{ownerReference}}},
	}
	// The metadata-deny NetworkPolicy is a guardrail this controller does not
	// create, so deleting it is out of bounds and it belongs on the survivor
	// side of this test, not the deleted side. Owned here on purpose: an owner
	// reference is the one thing that would have made deleting it defensible,
	// and it must survive even so.
	guardrail := &networkingv1.NetworkPolicy{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-sandbox-metadata-deny", Namespace: "test-ns", OwnerReferences: []metav1.OwnerReference{ownerReference}}}

	objects := append([]client.Object{agent, guardrail}, removed...)
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append(objects, live...)...).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	if err := r.deleteLegacyCredentialIsolationResources(context.Background(), agent); err != nil {
		t.Fatalf("deleteLegacyCredentialIsolationResources failed: %v", err)
	}
	for _, object := range removed {
		err := cl.Get(context.Background(), client.ObjectKeyFromObject(object), object)
		if !errors.IsNotFound(err) {
			t.Errorf("expected legacy %T to be deleted, got %v", object, err)
		}
	}
	for _, object := range live {
		if err := cl.Get(context.Background(), client.ObjectKeyFromObject(object), object); err != nil {
			t.Errorf("expected credential proxy %T %s to survive the legacy cleanup, got %v",
				object, object.GetName(), err)
		}
	}
	surviving := &networkingv1.NetworkPolicy{}
	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(guardrail), surviving); err != nil {
		t.Errorf("the metadata-deny NetworkPolicy is a guardrail the controller does not create; it must survive a reconcile, got %v", err)
	}
}

// TestLegacyCleanupSkipsAnUnownedObjectUnderItsNames (#3871): the legacy
// cleanup runs on every reconcile, and a Deployment or
// ServiceAccount named <agent>-sandbox that this PlatformAgent does not
// control is somebody else's. It is left as found and the cleanup completes;
// refusing it stopped everything after this step, the status write included.
func TestLegacyCleanupSkipsAnUnownedObjectUnderItsNames(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns", UID: "agent-uid"}}
	planted := []client.Object{
		&appsv1.Deployment{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-sandbox", Namespace: "test-ns"}},
		&corev1.ServiceAccount{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-sandbox", Namespace: "test-ns"}},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(append([]client.Object{agent}, planted...)...).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	if err := r.deleteLegacyCredentialIsolationResources(ctx, agent); err != nil {
		t.Fatalf("an unowned object under a legacy name stopped the cleanup: %v", err)
	}
	for _, obj := range planted {
		got := obj.DeepCopyObject().(client.Object)
		if err := cl.Get(ctx, client.ObjectKeyFromObject(obj), got); err != nil {
			t.Errorf("the unowned %T is gone: %v", obj, err)
			continue
		}
		if refs := got.GetOwnerReferences(); len(refs) != 0 {
			t.Errorf("the unowned %T was adopted: owner references %+v", obj, refs)
		}
	}
}

// TestReconcileDoesNotDeleteTheMetadataDenyGuardrail runs a full Reconcile
// rather than the cleanup helper alone, so the assertion holds no matter which
// step of Reconcile a future change wires the deletion into.
//
// The unowned case is the one that was a live bug rather than only a doctrinal
// one. The operator stopped creating this policy, so a copy applied by hand —
// which the security documentation tells an operator to do — is owned by
// nobody, hit the IsControlledBy guard, and returned "refusing to delete
// unowned legacy *v1.NetworkPolicy" from every reconcile. The cleanup runs
// after the workload and before updateStatusReady, so the CR's status stopped
// tracking reality while the agent itself kept running. Both cases are checked
// here because the fix has to be "the name is off the list", not "the guard
// got friendlier".
func TestReconcileDoesNotDeleteTheMetadataDenyGuardrail(t *testing.T) {
	for _, tc := range []struct {
		name  string
		owned bool
	}{
		{name: "applied by the operator in an earlier release", owned: true},
		{name: "applied by hand, owned by nobody", owned: false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			scheme := setupScheme()
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{
					Name:       "test-agent",
					Namespace:  "test-ns",
					UID:        types.UID("agent-uid"),
					Finalizers: []string{platformAgentFinalizer},
				},
				Spec: agentv1alpha1.PlatformAgentSpec{
					Harness: &agentv1alpha1.HarnessSpec{
						ProjectID:   "proj",
						Location:    "us-central1",
						ClusterName: "cluster",
					},
				},
			}
			policy := &networkingv1.NetworkPolicy{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-agent-sandbox-metadata-deny",
					Namespace: "test-ns",
				},
			}
			if tc.owned {
				policy.OwnerReferences = []metav1.OwnerReference{{
					APIVersion: agentv1alpha1.GroupVersion.String(),
					Kind:       "PlatformAgent",
					Name:       agent.Name,
					UID:        agent.UID,
					Controller: ptr.To(true),
				}}
			}
			cl := fake.NewClientBuilder().
				WithScheme(scheme).
				WithObjects(agent, policy).
				WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
				WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
				Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

			req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
			if _, err := r.Reconcile(context.Background(), req); err != nil {
				t.Fatalf("Reconcile failed: %v", err)
			}

			if err := cl.Get(context.Background(), client.ObjectKeyFromObject(policy), &networkingv1.NetworkPolicy{}); err != nil {
				t.Fatalf("Reconcile deleted the metadata-deny NetworkPolicy; a controller must not delete a guardrail it did not create: %v", err)
			}

			// The status is the half the hot loop took away: the reconcile
			// returned an error before updateStatusReady, so the CR stopped
			// being updated at all. Asserting only that the policy survived
			// would pass against a controller that still errors out.
			stored := &agentv1alpha1.PlatformAgent{}
			if err := cl.Get(context.Background(), client.ObjectKeyFromObject(agent), stored); err != nil {
				t.Fatalf("failed to re-read the agent: %v", err)
			}
			if stored.Status.Phase == "" {
				t.Error("Reconcile completed without writing a status phase; the legacy cleanup is still " +
					"failing the reconcile before updateStatusReady")
			}
		})
	}
}

// Two agents whose instance labels collide: namespace team with agent a-x and
// namespace team-a with agent x both label as team-a-x. The legacy sweep selects
// by that label, so it must check the name's :<namespace>:<name> suffix before
// deleting, or one agent's reconcile and teardown remove the other's cluster RBAC.
func TestRBACSweepLeavesAnotherAgentWithTheSameInstanceLabel(t *testing.T) {
	ctx := context.Background()
	scheme := setupScheme()
	a := a2aTestAgent()
	a.Namespace, a.Name, a.UID = "team", "a-x", "uid-a"
	b := a2aTestAgent()
	b.Namespace, b.Name, b.UID = "team-a", "x", "uid-b"
	if instanceLabel(a.Namespace, a.Name) != instanceLabel(b.Namespace, b.Name) {
		t.Fatalf("the fixture's instance labels do not collide: %q, %q", instanceLabel(a.Namespace, a.Name), instanceLabel(b.Namespace, b.Name))
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(a, b).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	if err := r.reconcileRBAC(ctx, b); err != nil {
		t.Fatal(err)
	}
	if err := r.reconcileCredentialBrokerTokenReviewRBAC(ctx, b); err != nil {
		t.Fatal(err)
	}
	bObjects := []client.Object{
		&rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:minimal:team-a:x"}},
		&rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:minimal:team-a:x"}},
		&rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:tokenreview:team-a:x"}},
		&rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:tokenreview:team-a:x"}},
	}
	survives := func(when string) {
		t.Helper()
		for _, obj := range bObjects {
			if err := cl.Get(ctx, client.ObjectKeyFromObject(obj), obj); err != nil {
				t.Errorf("%s: agent team-a/x's %T %s: %v", when, obj, obj.GetName(), err)
			}
		}
	}
	survives("setup")
	if err := r.reconcileRBAC(ctx, a); err != nil {
		t.Fatal(err)
	}
	survives("after agent team/a-x reconciled")
	if err := r.cleanupAgentRBAC(ctx, a, true); err != nil {
		t.Fatal(err)
	}
	survives("after agent team/a-x's teardown")
	if err := cl.Get(ctx, types.NamespacedName{Name: "kubeagents:minimal:team:a-x"}, &rbacv1.ClusterRoleBinding{}); !errors.IsNotFound(err) {
		t.Errorf("agent team/a-x's teardown left its own minimal binding: %v", err)
	}
}

func TestAgentRBACName(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Namespace: "team", Name: "a-x"}}
	for name, want := range map[string]bool{
		"kubeagents:minimal:team:a-x":                 true,
		"kubeagents:tokenreview:team:a-x":             true,
		"kubeagents:viewer:team:a-x":                  true,
		"kubeagents:a2a-callout-tokenreview:team:a-x": true,
		"kubeagents:minimal:team-a:x":                 false,
		"kubeagents:minimal:other-team:a-x":           false,
		"kubeagents:minimal:team:other-a-x":           false,
		"kubeagents-team-a-x":                         false,
		"cluster-admin":                               false,
	} {
		if got := agentRBACName(name, agent); got != want {
			t.Errorf("agentRBACName(%q) = %v, want %v", name, got, want)
		}
	}
}

func TestReconcileRBAC_DeletesLegacyRBAC(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}
	legacyViewer := &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name: "kubeagents:viewer:test-ns:test-agent",
			Labels: map[string]string{
				"app.kubernetes.io/instance": "test-ns-test-agent",
				"app.kubernetes.io/part-of":  "kube-agents",
			},
		},
		Subjects: []rbacv1.Subject{{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"}},
	}
	legacyExplorerCRB := &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name: "kubeagents:explorer:test-ns:test-agent",
			Labels: map[string]string{
				"app.kubernetes.io/instance": "test-ns-test-agent",
				"app.kubernetes.io/part-of":  "kube-agents",
			},
		},
		Subjects: []rbacv1.Subject{{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"}},
	}
	legacyExplorerCR := &rbacv1.ClusterRole{
		ObjectMeta: metav1.ObjectMeta{
			Name: "kubeagents:explorer:test-ns:test-agent",
			Labels: map[string]string{
				"app.kubernetes.io/instance": "test-ns-test-agent",
				"app.kubernetes.io/part-of":  "kube-agents",
			},
		},
	}
	legacyRoleBinding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:legacy:test-ns:test-agent", Namespace: "test-ns"},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"},
		},
	}
	unrelatedRoleBinding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "kubeagents-other-agent-rolebinding", Namespace: "test-ns"},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "other-agent", Namespace: "test-ns"},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, legacyViewer, legacyExplorerCRB, legacyExplorerCR, legacyRoleBinding, unrelatedRoleBinding).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	if err := r.reconcileRBAC(context.Background(), agent); err != nil {
		t.Fatalf("reconcileRBAC failed: %v", err)
	}

	for _, obj := range []client.Object{legacyViewer, legacyExplorerCRB, legacyExplorerCR, legacyRoleBinding} {
		if err := cl.Get(context.Background(), client.ObjectKeyFromObject(obj), obj); !errors.IsNotFound(err) {
			t.Errorf("expected legacy RBAC %T %s to be deleted, got %v", obj, obj.GetName(), err)
		}
	}

	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(unrelatedRoleBinding), unrelatedRoleBinding); err != nil {
		t.Errorf("expected unrelated RoleBinding %s to be preserved, got error: %v", unrelatedRoleBinding.GetName(), err)
	}
}

// Two agents in one namespace binding the same ServiceAccount: the RoleBinding
// sweep matches bindings by subject, so it must check the binding's
// :<namespace>:<name> suffix too, or one agent's reconcile and teardown remove
// the other's local binding. (The leader binding names the gateway's
// ServiceAccount, not the shared one; it is checked as a bystander.)
func TestRBACSweepLeavesAnotherAgentSharingTheServiceAccount(t *testing.T) {
	ctx := context.Background()
	scheme := setupScheme()
	shared := &agentv1alpha1.SecuritySpec{ServiceAccountName: "shared-sa"}
	a := a2aTestAgent()
	a.Name, a.UID = "alpha", "uid-alpha"
	a.Spec.Security = shared.DeepCopy()
	b := a2aTestAgent()
	b.Name, b.UID = "beta", "uid-beta"
	b.Spec.Security = shared.DeepCopy()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(a, b).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	if err := r.reconcileRBAC(ctx, b); err != nil {
		t.Fatal(err)
	}
	bBindings := []client.Object{
		&rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Namespace: b.Namespace, Name: fmt.Sprintf("kubeagents:local:%s:beta", b.Namespace)}},
		&rbacv1.RoleBinding{ObjectMeta: metav1.ObjectMeta{Namespace: b.Namespace, Name: fmt.Sprintf("kubeagents:leader:%s:beta", b.Namespace)}},
	}
	survives := func(when string) {
		t.Helper()
		for _, obj := range bBindings {
			if err := cl.Get(ctx, client.ObjectKeyFromObject(obj), obj); err != nil {
				t.Errorf("%s: agent beta's RoleBinding %s: %v", when, obj.GetName(), err)
			}
		}
	}
	survives("setup")
	if err := r.reconcileRBAC(ctx, a); err != nil {
		t.Fatal(err)
	}
	survives("after agent alpha reconciled")
	if err := r.cleanupAgentRBAC(ctx, a, true); err != nil {
		t.Fatal(err)
	}
	survives("after agent alpha's teardown")
	own := types.NamespacedName{Namespace: a.Namespace, Name: fmt.Sprintf("kubeagents:local:%s:alpha", a.Namespace)}
	if err := cl.Get(ctx, own, &rbacv1.RoleBinding{}); !errors.IsNotFound(err) {
		t.Errorf("agent alpha's teardown left its own local binding: %v", err)
	}
}

func TestReconcileRBAC_DeletesLegacyRBAC_ServiceAccountSwap(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Security: &agentv1alpha1.SecuritySpec{
					ServiceAccountName: "custom-sa",
				},
			},
		},
	}
	oldDefaultSARoleBinding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{Name: "kubeagents:legacy:test-ns:test-agent", Namespace: "test-ns"},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, oldDefaultSARoleBinding).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	if err := r.reconcileRBAC(context.Background(), agent); err != nil {
		t.Fatalf("reconcileRBAC failed: %v", err)
	}

	if err := cl.Get(context.Background(), client.ObjectKeyFromObject(oldDefaultSARoleBinding), oldDefaultSARoleBinding); !errors.IsNotFound(err) {
		t.Errorf("expected old default SA RoleBinding %s to be deleted after SA swap, got %v", oldDefaultSARoleBinding.GetName(), err)
	}
}

func TestReconcileRBAC_DisallowSecretsReadAndExistingInstallPreservation(t *testing.T) {
	scheme := setupScheme()
	roleName := "kubeagents:minimal:test-ns:test-agent"

	t.Run("new install with unset DisallowSecretsRead omits secrets", func(t *testing.T) {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		}
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		if err := r.reconcileRBAC(context.Background(), agent); err != nil {
			t.Fatalf("reconcileRBAC failed: %v", err)
		}
		var role rbacv1.ClusterRole
		if err := cl.Get(context.Background(), client.ObjectKey{Name: roleName}, &role); err != nil {
			t.Fatalf("Get ClusterRole failed: %v", err)
		}
		if clusterRoleGrantsCoreSecrets(&role) {
			t.Fatalf("expected new install ClusterRole to omit secrets when DisallowSecretsRead is unset, got %v", role.Rules[0].Resources)
		}
	})

	t.Run("new install with DisallowSecretsRead=false grants secrets", func(t *testing.T) {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				AgentSpec: agentv1alpha1.AgentSpec{
					Security: &agentv1alpha1.SecuritySpec{
						DisallowSecretsRead: ptr.To(false),
					},
				},
			},
		}
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		if err := r.reconcileRBAC(context.Background(), agent); err != nil {
			t.Fatalf("reconcileRBAC failed: %v", err)
		}
		var role rbacv1.ClusterRole
		if err := cl.Get(context.Background(), client.ObjectKey{Name: roleName}, &role); err != nil {
			t.Fatalf("Get ClusterRole failed: %v", err)
		}
		if !clusterRoleGrantsCoreSecrets(&role) {
			t.Fatalf("expected DisallowSecretsRead=false to grant secrets on a new install, got %v", role.Rules[0].Resources)
		}
	})

	t.Run("existing install with secrets keeps secrets when DisallowSecretsRead is unset", func(t *testing.T) {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		}
		existingRole := buildMinimalPlatformRoleWithSecrets(agent, true)
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, existingRole).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		if err := r.reconcileRBAC(context.Background(), agent); err != nil {
			t.Fatalf("reconcileRBAC failed: %v", err)
		}
		var role rbacv1.ClusterRole
		if err := cl.Get(context.Background(), client.ObjectKey{Name: roleName}, &role); err != nil {
			t.Fatalf("Get ClusterRole failed: %v", err)
		}
		if !clusterRoleGrantsCoreSecrets(&role) {
			t.Fatalf("expected existing ClusterRole with secrets to keep secrets when DisallowSecretsRead is unset, got %v", role.Rules[0].Resources)
		}
	})

	t.Run("existing install without secrets keeps existing RBAC when DisallowSecretsRead is unset", func(t *testing.T) {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		}
		existingRole := buildMinimalPlatformRoleWithSecrets(agent, false)
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, existingRole).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		if err := r.reconcileRBAC(context.Background(), agent); err != nil {
			t.Fatalf("reconcileRBAC failed: %v", err)
		}
		var role rbacv1.ClusterRole
		if err := cl.Get(context.Background(), client.ObjectKey{Name: roleName}, &role); err != nil {
			t.Fatalf("Get ClusterRole failed: %v", err)
		}
		if clusterRoleGrantsCoreSecrets(&role) {
			t.Fatalf("expected existing ClusterRole without secrets to omit secrets when DisallowSecretsRead is unset, got %v", role.Rules[0].Resources)
		}
	})

	t.Run("existing install without secrets adds secrets when DisallowSecretsRead is false", func(t *testing.T) {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				AgentSpec: agentv1alpha1.AgentSpec{
					Security: &agentv1alpha1.SecuritySpec{
						DisallowSecretsRead: ptr.To(false),
					},
				},
			},
		}
		existingRole := buildMinimalPlatformRoleWithSecrets(agent, false)
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, existingRole).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		if err := r.reconcileRBAC(context.Background(), agent); err != nil {
			t.Fatalf("reconcileRBAC failed: %v", err)
		}
		var role rbacv1.ClusterRole
		if err := cl.Get(context.Background(), client.ObjectKey{Name: roleName}, &role); err != nil {
			t.Fatalf("Get ClusterRole failed: %v", err)
		}
		if !clusterRoleGrantsCoreSecrets(&role) {
			t.Fatalf("expected DisallowSecretsRead=false to grant secrets on existing ClusterRole, got %v", role.Rules[0].Resources)
		}
	})

	t.Run("DisallowSecretsRead=true omits secrets on new and existing installs", func(t *testing.T) {
		agent := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				AgentSpec: agentv1alpha1.AgentSpec{
					Security: &agentv1alpha1.SecuritySpec{
						DisallowSecretsRead: ptr.To(true),
					},
				},
			},
		}
		existingRole := buildMinimalPlatformRoleWithSecrets(agent, true)
		cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, existingRole).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
		if err := r.reconcileRBAC(context.Background(), agent); err != nil {
			t.Fatalf("reconcileRBAC failed: %v", err)
		}
		var role rbacv1.ClusterRole
		if err := cl.Get(context.Background(), client.ObjectKey{Name: roleName}, &role); err != nil {
			t.Fatalf("Get ClusterRole failed: %v", err)
		}
		if clusterRoleGrantsCoreSecrets(&role) {
			t.Fatalf("expected DisallowSecretsRead=true to omit secrets, got %v", role.Rules[0].Resources)
		}
	})
}

func TestPlatformAgentReconciler_Reconcile_MissingRuntimeClass(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-missing-rc",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Availability: &agentv1alpha1.AvailabilitySpec{
						RuntimeClassName: ptr.To("gvisor"),
					},
				},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	req := ctrl.Request{
		NamespacedName: types.NamespacedName{
			Name:      "test-agent-missing-rc",
			Namespace: "test-ns",
		},
	}
	ctx := context.Background()

	// 1st Reconcile: Adds finalizer
	_, err := r.Reconcile(ctx, req)
	if err != nil {
		t.Fatalf("Reconcile 1 failed: %v", err)
	}

	// 2nd Reconcile: Validates RuntimeClass and halts deployment creation
	res, err := r.Reconcile(ctx, req)
	if err != nil {
		t.Fatalf("Reconcile 2 failed: %v", err)
	}
	if res.RequeueAfter != 30*time.Second {
		t.Errorf("expected RequeueAfter 30s, got %v", res.RequeueAfter)
	}

	// Verify status is Degraded
	updatedAgent := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updatedAgent); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	if updatedAgent.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase Degraded, got %q", updatedAgent.Status.Phase)
	}
	cond := meta.FindStatusCondition(updatedAgent.Status.Conditions, "Ready")
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != "RuntimeClassNotFound" {
		t.Errorf("expected Ready condition False with reason RuntimeClassNotFound, got %v", cond)
	}

	// Verify Deployment was NOT created
	dep := &appsv1.Deployment{}
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-missing-rc-gateway", Namespace: "test-ns"}, dep)
	if !errors.IsNotFound(err) {
		t.Errorf("expected Deployment to not be created when RuntimeClass is missing, got err: %v", err)
	}
}

func TestPlatformAgentReconciler_Reconcile_UniverseDomainUnderGoogleapis(t *testing.T) {
	scheme := setupScheme()
	const name, namespace = "test-agent-universe", "test-ns"

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:      "sample-project",
				Location:       kindLocation,
				ClusterName:    "host-cluster",
				UniverseDomain: "mtls.googleapis.com",
			},
		},
	}
	// A workload from an earlier reconcile, before the value was set.
	running := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: name + "-gateway", Namespace: namespace, Labels: map[string]string{"kept": "yes"}},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, running).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: name, Namespace: namespace}}
	ctx := context.Background()

	// 1st Reconcile adds the finalizer; the 2nd reaches the universe-domain check.
	for i := 1; i <= 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i, err)
		}
	}

	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	if updated.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase Degraded, got %q", updated.Status.Phase)
	}
	cond := meta.FindStatusCondition(updated.Status.Conditions, "Ready")
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != reasonUniverseDomainMismatch {
		t.Fatalf("expected Ready False with reason %s, got %v", reasonUniverseDomainMismatch, cond)
	}
	// The message says what is wrong and what to set.
	for _, want := range []string{`"mtls.googleapis.com" is under`, `Set spec.harness.universeDomain to "googleapis.com"`} {
		if !strings.Contains(cond.Message, want) {
			t.Errorf("Ready message %q does not contain %q", cond.Message, want)
		}
	}

	// The workload that ran before stays as it was.
	kept := &appsv1.Deployment{}
	if err := cl.Get(ctx, types.NamespacedName{Name: name + "-gateway", Namespace: namespace}, kept); err != nil {
		t.Fatalf("the running Deployment is gone: %v", err)
	}
	if kept.Labels["kept"] != "yes" || len(kept.Spec.Template.Spec.Containers) != 0 {
		t.Errorf("the running Deployment was rewritten: labels %v, %d containers", kept.Labels, len(kept.Spec.Template.Spec.Containers))
	}
	// And nothing is rendered for the refused value.
	deployments := &appsv1.DeploymentList{}
	if err := cl.List(ctx, deployments, client.InNamespace(namespace)); err != nil {
		t.Fatalf("list Deployments: %v", err)
	}
	if len(deployments.Items) != 1 {
		t.Errorf("expected only the Deployment that ran before, got %d", len(deployments.Items))
	}
	statefulSets := &appsv1.StatefulSetList{}
	if err := cl.List(ctx, statefulSets, client.InNamespace(namespace)); err != nil {
		t.Fatalf("list StatefulSets: %v", err)
	}
	if len(statefulSets.Items) != 0 {
		t.Errorf("expected no StatefulSet for a refused universe domain, got %d", len(statefulSets.Items))
	}
}

func TestPlatformAgentReconciler_Reconcile_RefusedKeptUniverseDomainIsNotRendered(t *testing.T) {
	scheme := setupScheme()
	const name, namespace = "test-agent-kept-universe", "test-ns"

	// The user removed a refused spec.harness.universeDomain, and the status
	// still holds the value from before the operator refused it.
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "sample-project",
				Location:    "us-central1",
				ClusterName: "host-cluster",
			},
		},
	}
	agent.Status.ResolvedUniverseDomain = "mtls.googleapis.com"
	agent.Status.UniverseDomainSource = universeDomainSourceSpec

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	// The metadata probe fails, which is when the operator keeps the status value.
	r := &PlatformAgentReconciler{
		Client:                 cl,
		Scheme:                 scheme,
		UniverseDomainDetector: func(context.Context) (string, bool) { return "", false },
	}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: name, Namespace: namespace}}
	ctx := context.Background()

	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, stored); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	if stored.Status.ResolvedUniverseDomain != "mtls.googleapis.com" {
		t.Fatalf("the fake API server did not keep the status this test starts from: %q", stored.Status.ResolvedUniverseDomain)
	}

	// 1st Reconcile adds the finalizer; the 2nd reaches the universe-domain check.
	var res ctrl.Result
	for i := 1; i <= 2; i++ {
		var err error
		if res, err = r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i, err)
		}
	}
	// The universe domain is not known, so the reconcile asks again and renders nothing.
	if res.RequeueAfter != universeDomainMetadataRetryWindow {
		t.Errorf("expected RequeueAfter %v, got %v", universeDomainMetadataRetryWindow, res.RequeueAfter)
	}
	deployments := &appsv1.DeploymentList{}
	if err := cl.List(ctx, deployments, client.InNamespace(namespace)); err != nil {
		t.Fatalf("list Deployments: %v", err)
	}
	statefulSets := &appsv1.StatefulSetList{}
	if err := cl.List(ctx, statefulSets, client.InNamespace(namespace)); err != nil {
		t.Fatalf("list StatefulSets: %v", err)
	}
	if len(deployments.Items) != 0 || len(statefulSets.Items) != 0 {
		t.Errorf("expected no workload rendered for a refused kept universe domain, got %d Deployments and %d StatefulSets",
			len(deployments.Items), len(statefulSets.Items))
	}
}

func TestPlatformAgentReconciler_Reconcile_ExistingRuntimeClass(t *testing.T) {
	scheme := setupScheme()

	rc := &nodev1.RuntimeClass{
		ObjectMeta: metav1.ObjectMeta{
			Name: "gvisor",
		},
		Handler: "gvisor",
	}

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-existing-rc",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Availability: &agentv1alpha1.AvailabilitySpec{
						RuntimeClassName: ptr.To("gvisor"),
					},
				},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent), rc).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	req := ctrl.Request{
		NamespacedName: types.NamespacedName{
			Name:      "test-agent-existing-rc",
			Namespace: "test-ns",
		},
	}
	ctx := context.Background()

	// 1st Reconcile: Adds finalizer
	_, err := r.Reconcile(ctx, req)
	if err != nil {
		t.Fatalf("Reconcile 1 failed: %v", err)
	}

	// 2nd Reconcile: Validates existing RuntimeClass and creates resources
	res, err := r.Reconcile(ctx, req)
	if err != nil {
		t.Fatalf("Reconcile 2 failed: %v", err)
	}
	// There is no collector Service in the fake client, so telemetry falls
	// through to the managed default and asks to be re-probed later. The A2A
	// stack is still converging (no controller runs the fake's workloads), and
	// its pending requeue is the soonest ask, so the pass returns it -- which
	// still meets the telemetry deadline, by a requeue that also picks up a
	// rotated key.
	if res.RequeueAfter != a2aPendingRequeue {
		t.Errorf("expected RequeueAfter %v, got %v", a2aPendingRequeue, res.RequeueAfter)
	}
	if res.RequeueAfter > otelRediscoverAfter {
		t.Errorf("RequeueAfter %v misses the telemetry re-probe deadline %v", res.RequeueAfter, otelRediscoverAfter)
	}

	// Verify Deployment was created with RuntimeClassName "gvisor"
	dep := &appsv1.Deployment{}
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-existing-rc-gateway", Namespace: "test-ns"}, dep)
	if err != nil {
		t.Fatalf("expected Deployment to be created when RuntimeClass exists, got err: %v", err)
	}
	if dep.Spec.Template.Spec.RuntimeClassName == nil || *dep.Spec.Template.Spec.RuntimeClassName != "gvisor" {
		t.Errorf("expected Deployment RuntimeClassName 'gvisor', got %v", dep.Spec.Template.Spec.RuntimeClassName)
	}

	// Verify status is not Degraded
	updatedAgent := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updatedAgent); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	if updatedAgent.Status.Phase == "Degraded" {
		t.Errorf("expected Status.Phase not Degraded when RuntimeClass exists, got %q", updatedAgent.Status.Phase)
	}
}

func TestPlatformAgentReconciler_Reconcile_PodUnschedulable(t *testing.T) {
	scheme := setupScheme()

	rc := &nodev1.RuntimeClass{
		ObjectMeta: metav1.ObjectMeta{
			Name: "gvisor",
		},
		Handler: "gvisor",
	}

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-unschedulable",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				Deployment: &agentv1alpha1.DeploymentSpec{
					Availability: &agentv1alpha1.AvailabilitySpec{
						RuntimeClassName: ptr.To("gvisor"),
					},
				},
			},
		},
	}

	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-unschedulable-sandbox-pod",
			Namespace: "test-ns",
			Labels: map[string]string{
				"app": "test-agent-unschedulable-gateway",
			},
		},
		// As the agent pod renders it: the CR's RuntimeClass on the pod,
		// which is what lets the scan blame the RuntimeClass.
		Spec: corev1.PodSpec{RuntimeClassName: ptr.To("gvisor")},
		Status: corev1.PodStatus{
			Phase: corev1.PodPending,
			Conditions: []corev1.PodCondition{
				{
					Type:    corev1.PodScheduled,
					Status:  corev1.ConditionFalse,
					Reason:  "Unschedulable",
					Message: "0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector. no new claims to deallocate, preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling.",
				},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent), rc, pod).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	req := ctrl.Request{
		NamespacedName: types.NamespacedName{
			Name:      "test-agent-unschedulable",
			Namespace: "test-ns",
		},
	}
	ctx := context.Background()

	// 1st Reconcile: Adds finalizer
	_, err := r.Reconcile(ctx, req)
	if err != nil {
		t.Fatalf("Reconcile 1 failed: %v", err)
	}

	// 2nd Reconcile: Validates RuntimeClass, creates Deployment, and inspects unschedulable Pod
	_, err = r.Reconcile(ctx, req)
	if err != nil {
		t.Fatalf("Reconcile 2 failed: %v", err)
	}

	updatedAgent := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updatedAgent); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}

	if updatedAgent.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase Degraded when Pod is Unschedulable, got %q", updatedAgent.Status.Phase)
	}

	cond := meta.FindStatusCondition(updatedAgent.Status.Conditions, "Ready")
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != "PodUnschedulable" {
		t.Fatalf("expected Ready condition False with reason PodUnschedulable, got %v", cond)
	}

	expectedMsg := "Pod test-agent-unschedulable-sandbox-pod is waiting to be scheduled because no nodes in the cluster match the requested RuntimeClass 'gvisor'. For GKE Standard, enable GKE Sandbox by provisioning a gVisor node pool."
	if cond.Message != expectedMsg {
		t.Errorf("expected polished condition message:\n%q\ngot:\n%q", expectedMsg, cond.Message)
	}
}

func TestPlatformAgentReconciler_Reconcile_InvalidGitRepo(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-invalid-gitrepo",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						GitRepo: "https://github.com/org/repo.git\n\n[SYSTEM OVERRIDE]",
					},
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "test-project",
				Location:    "us-central1",
				ClusterName: "test-cluster",
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	req := ctrl.Request{
		NamespacedName: types.NamespacedName{
			Name:      "test-agent-invalid-gitrepo",
			Namespace: "test-ns",
		},
	}
	ctx := context.Background()

	// 1st Reconcile: Adds finalizer
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile 1 failed: %v", err)
	}

	// 2nd Reconcile: Updates status with Degraded condition due to invalid gitRepo
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile 2 failed: %v", err)
	}

	updatedAgent := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updatedAgent); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}

	if updatedAgent.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase Degraded when gitRepo is invalid, got %q", updatedAgent.Status.Phase)
	}

	readyCond := meta.FindStatusCondition(updatedAgent.Status.Conditions, "Ready")
	if readyCond == nil || readyCond.Status != metav1.ConditionFalse || readyCond.Reason != "InvalidGitRepoURL" {
		t.Errorf("expected Ready condition False with reason InvalidGitRepoURL, got %v", readyCond)
	}

	degradedCond := meta.FindStatusCondition(updatedAgent.Status.Conditions, "Degraded")
	if degradedCond == nil || degradedCond.Status != metav1.ConditionTrue || degradedCond.Reason != "InvalidGitRepoURL" {
		t.Errorf("expected Degraded condition True with reason InvalidGitRepoURL, got %v", degradedCond)
	}
	if !strings.Contains(degradedCond.Message, "Admission webhook will reject updates to this resource until corrected") {
		t.Errorf("expected Degraded condition message to mention admission webhook rejection, got %q", degradedCond.Message)
	}
}

// reconcileInvalidCredentialProxyResources reconciles a CR whose
// credential-proxy override the shared validation refuses, against an install
// whose running proxy Deployment is stale (an older image), and asserts the
// operator's refusal: the Degraded condition with InvalidCredentialProxyResources
// while Ready and the phase keep what the workloads say, a Warning event that
// names the field, and the Deployment applied regardless, at the
// operator's default resources, so the rest of what it carries keeps flowing.
// The webhook is not in the loop, as on a chart install, which leaves it off.
func reconcileInvalidCredentialProxyResources(t *testing.T, override *corev1.ResourceRequirements, wantField string) string {
	t.Helper()
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-proxy-resources", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{Deployment: &agentv1alpha1.DeploymentSpec{
				CredentialProxy: &agentv1alpha1.CredentialProxySpec{Resources: override},
			}},
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
		},
	}
	atDefaults := agent.DeepCopy()
	atDefaults.Spec.Deployment.CredentialProxy = nil
	running := buildCredentialProxyDeployment(atDefaults, "policy-hash")
	staleImage := "example.invalid/stale-credential-proxy:old"
	running.Spec.Template.Spec.Containers[0].Image = staleImage

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent), running).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	recorder := record.NewFakeRecorder(64)
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: recorder}
	req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
	ctx := context.Background()

	for i := range 2 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i+1, err)
		}
	}

	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	// Degraded only: the proxy runs at the defaults, so the phase and Ready
	// keep what the workloads say (here, not yet ready).
	if updated.Status.Phase == "Degraded" {
		t.Errorf("Status.Phase = Degraded; the refusal is reported on the Degraded condition only")
	}
	degraded := meta.FindStatusCondition(updated.Status.Conditions, "Degraded")
	if degraded == nil || degraded.Status != metav1.ConditionTrue || degraded.Reason != conditionReasonInvalidCredentialProxyResources {
		t.Fatalf("Degraded condition = %v, want True/%s", degraded, conditionReasonInvalidCredentialProxyResources)
	}
	if !strings.Contains(degraded.Message, wantField) {
		t.Errorf("Degraded message %q does not name %s", degraded.Message, wantField)
	}
	if ready := meta.FindStatusCondition(updated.Status.Conditions, "Ready"); ready == nil || ready.Reason == conditionReasonInvalidCredentialProxyResources {
		t.Errorf("Ready condition = %v; the refusal is reported on Degraded only", ready)
	}

	// With every workload ready, Ready is True and the phase Ready while
	// Degraded still carries the refusal. The workloads' status is written
	// after the reconciles, and the status writer is driven directly.
	markEveryWorkloadReady(t, ctx, cl, r, req, agent)
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	r.APIReader = cl
	phase, _, err := r.updateStatusReady(ctx, updated, "", otlpSourceNone, r.resolveNetpolProfile(ctx, updated), a2aStateFrom(t, ctx, r, updated))
	if err != nil {
		t.Fatalf("updateStatusReady failed: %v", err)
	}
	if phase != "Ready" {
		t.Errorf("phase with every workload ready = %q, want Ready", phase)
	}
	if ready := meta.FindStatusCondition(updated.Status.Conditions, "Ready"); ready == nil || ready.Status != metav1.ConditionTrue {
		t.Errorf("Ready condition with every workload ready = %v, want True", ready)
	}
	if degraded := meta.FindStatusCondition(updated.Status.Conditions, "Degraded"); degraded == nil || degraded.Status != metav1.ConditionTrue || degraded.Reason != conditionReasonInvalidCredentialProxyResources {
		t.Errorf("Degraded condition with every workload ready = %v, want True/%s", degraded, conditionReasonInvalidCredentialProxyResources)
	}

	dep := &appsv1.Deployment{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(running), dep); err != nil {
		t.Fatalf("the proxy Deployment is gone: %v", err)
	}
	var proxy *corev1.Container
	for i := range dep.Spec.Template.Spec.Containers {
		if dep.Spec.Template.Spec.Containers[i].Name == credentialProxyContainerName {
			proxy = &dep.Spec.Template.Spec.Containers[i]
		}
	}
	if proxy == nil {
		t.Fatalf("no %s container in the proxy Deployment", credentialProxyContainerName)
	}
	if want := resolveCredentialProxyImage(agent.Spec.Deployment); proxy.Image != want || proxy.Image == staleImage {
		t.Errorf("the proxy container's image = %q, want %q; a refused override must not stop the Deployment being applied", proxy.Image, want)
	}
	// The operator's defaults, read from the merge with no override, so a
	// change to them does not need a second copy here.
	wantResources := withEphemeralStorageRequest(resolveCredentialProxyResources(nil, sizingTierSmall))
	if !equality.Semantic.DeepEqual(proxy.Resources, wantResources) {
		t.Errorf("the proxy container's resources = %v, want the operator's defaults %v; a refused override is ignored", proxy.Resources, wantResources)
	}

	close(recorder.Events)
	var warned bool
	for event := range recorder.Events {
		if strings.HasPrefix(event, corev1.EventTypeWarning+" "+conditionReasonInvalidCredentialProxyResources) && strings.Contains(event, wantField) {
			warned = true
		}
	}
	if !warned {
		t.Errorf("no Warning %s event naming %s", conditionReasonInvalidCredentialProxyResources, wantField)
	}
	return degraded.Message
}

// markEveryWorkloadReady puts the whole render into the state Ready reads as
// up: the callout serving so the gateway gate lets the A2A gateway through
// (two passes), the provision Job complete, and every Deployment and
// StatefulSet in the namespace reporting its replicas ready. The fake client
// runs no controllers, so a test that wants the phase to reach Ready drives
// this itself before reading the status writer.
func markEveryWorkloadReady(t *testing.T, ctx context.Context, cl client.Client, r *PlatformAgentReconciler, req ctrl.Request, agent *agentv1alpha1.PlatformAgent) {
	t.Helper()
	letTheGatewayThrough(t, ctx, cl, r, req, agent)
	completeTheProvisionJob(t, ctx, cl, agent)
	deps := &appsv1.DeploymentList{}
	if err := cl.List(ctx, deps, client.InNamespace(agent.Namespace)); err != nil {
		t.Fatalf("list deployments: %v", err)
	}
	for i := range deps.Items {
		d := &deps.Items[i]
		want := int32(1)
		if d.Spec.Replicas != nil {
			want = *d.Spec.Replicas
		}
		d.Status.Replicas = want
		d.Status.ReadyReplicas = want
		if err := cl.Status().Update(ctx, d); err != nil {
			t.Fatalf("mark %s ready: %v", d.Name, err)
		}
	}
	stses := &appsv1.StatefulSetList{}
	if err := cl.List(ctx, stses, client.InNamespace(agent.Namespace)); err != nil {
		t.Fatalf("list statefulsets: %v", err)
	}
	for i := range stses.Items {
		st := &stses.Items[i]
		want := int32(1)
		if st.Spec.Replicas != nil {
			want = *st.Spec.Replicas
		}
		st.Status.Replicas = want
		st.Status.ReadyReplicas = want
		if err := cl.Status().Update(ctx, st); err != nil {
			t.Fatalf("mark %s ready: %v", st.Name, err)
		}
	}
}

// settleA2AStack drives a fake-client install to the state where the A2A
// stack asks for no sooner pass of its own (a2aProvisionState.wantsRequeue
// and a2aNATSShort both false): the callout serving so the gateway and the
// provision Job are created, the Job complete, every bus server and the
// gateway ready, and one Ready callout pod whose /status reports the rendered
// identity map taken. The gateway's leader election is off: with it on, a
// gateway asking for more than one replica rechecks the Lease every minute
// until a pod this fake never runs has taken it. Nothing runs these
// controllers in the fake, so a test that reads the steady-state requeue off
// Reconcile's tail does this first.
func settleA2AStack(t *testing.T, ctx context.Context, cl client.Client, r *PlatformAgentReconciler, req ctrl.Request, agent *agentv1alpha1.PlatformAgent) {
	t.Helper()
	t.Setenv(a2aGatewayElectionEnvVar, "false")
	markEveryWorkloadReady(t, ctx, cl, r, req, agent)
	version := r.renderedAuthMapVersion(ctx, agent)
	if version == "" {
		t.Fatal("settleA2AStack: no identity map shard rendered, so no callout answer can match it")
	}
	pod := statusCalloutPod(agent, a2aCalloutName(agent)+"-settled", "10.0.0.1", true)
	if err := cl.Create(ctx, pod); err != nil {
		t.Fatalf("settleA2AStack: create the callout pod: %v", err)
	}
	if err := cl.Status().Update(ctx, pod); err != nil {
		t.Fatalf("settleA2AStack: report the callout pod ready: %v", err)
	}
	r.calloutStatus = fakeCalloutStatus{pod.Status.PodIP: {Version: version}}
	for i := range 2 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("settleA2AStack: Reconcile %d: %v", i+1, err)
		}
	}
}

// A memory limit under the floor: rendered, the broker would turn its budget
// off and admit eight commands into 512Mi.
func TestPlatformAgentReconciler_Reconcile_CredentialProxyLimitUnderTheFloorIsRefused(t *testing.T) {
	reconcileInvalidCredentialProxyResources(t, &corev1.ResourceRequirements{
		Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("512Mi")},
	}, "spec.deployment.credentialProxy.resources.limits.memory")
}

// A request above the default limit: rendered, the API server refuses the
// Deployment as Invalid, which applyCredentialProxyDeployment reads as the
// immutable-selector case and answers by deleting the running proxy.
func TestPlatformAgentReconciler_Reconcile_CredentialProxyRequestAboveTheLimitIsRefused(t *testing.T) {
	reconcileInvalidCredentialProxyResources(t, &corev1.ResourceRequirements{
		Requests: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("3Gi")},
	}, "spec.deployment.credentialProxy.resources.requests.memory")
}

// An undeclared resource name is the author's and unbounded in length; quoted
// whole, a 33,000-character one would push the Degraded message past the CRD's
// 32768-character cap and fail every status write. The name is cut where it
// enters the field path, so the status write succeeds (the helper reads the
// condition back), the message stays bounded, and the reason after the path
// survives the cut.
func TestPlatformAgentReconciler_Reconcile_CredentialProxyRefusalOfALongNameIsBounded(t *testing.T) {
	name := corev1.ResourceName("example.com/" + strings.Repeat("x", 33000))
	msg := reconcileInvalidCredentialProxyResources(t, &corev1.ResourceRequirements{
		Limits: corev1.ResourceList{name: resource.MustParse("1")},
	}, "spec.deployment.credentialProxy.resources.limits.example.com/xxx")
	fixed := len(invalidCredentialProxyResourcesMsgFmt) - len("%s")
	if len(msg) > credentialProxyRefusalMessageBudget+fixed {
		t.Errorf("Degraded message is %d characters, want at most %d", len(msg), credentialProxyRefusalMessageBudget+fixed)
	}
	if !strings.Contains(msg, credentialProxyRefusalEllipsis+": ") {
		t.Errorf("Degraded message does not mark the cut name: %q", msg)
	}
	if !strings.Contains(msg, credentialProxyResourceNameRefusal) {
		t.Errorf("Degraded message dropped the reason: %q", msg)
	}
}

// The limit-without-request note is logged once per spec generation, not on
// every pass: the status write re-enqueues, owned objects change and the
// steady-state requeue fires, and a note repeated on each of them with no way
// to acknowledge it is noise. A spec change logs it again.
func TestPlatformAgentReconciler_Reconcile_CredentialProxyWarningLoggedOncePerGeneration(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-proxy-warning", Namespace: "test-ns", Generation: 1},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{Deployment: &agentv1alpha1.DeploymentSpec{
				CredentialProxy: &agentv1alpha1.CredentialProxySpec{Resources: &corev1.ResourceRequirements{
					// Above the 2Gi default request, so Autopilot's clamp is worth a note.
					Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("3Gi")},
				}},
			}},
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
		},
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(64)}
	req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
	var logged strings.Builder
	ctx := logr.NewContext(context.Background(), funcr.New(func(prefix, args string) { logged.WriteString(args + "\n") }, funcr.Options{}))
	const note = "limits.memory is set without requests.memory"

	for i := range 4 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i+1, err)
		}
	}
	if got := strings.Count(logged.String(), note); got != 1 {
		t.Fatalf("the note was logged %d times over four passes of generation 1, want once:\n%s", got, logged.String())
	}

	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	if updated.Status.ObservedGeneration != 1 {
		t.Fatalf("status.observedGeneration = %d, want 1", updated.Status.ObservedGeneration)
	}
	updated.Generation = 2
	if err := cl.Update(ctx, updated); err != nil {
		t.Fatalf("failed to bump the generation: %v", err)
	}
	for i := range 2 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d of generation 2 failed: %v", i+1, err)
		}
	}
	if got := strings.Count(logged.String(), note); got != 2 {
		t.Errorf("the note was logged %d times in all after the spec changed, want twice:\n%s", got, logged.String())
	}
}

// A generation that first went Degraded before the proxy step still logs the
// note once when it gets there. The RuntimeClass refusal runs earlier and
// records the generation as observed, so a gate on status.observedGeneration
// reads the generation as already seen once the RuntimeClass appears.
func TestPlatformAgentReconciler_Reconcile_CredentialProxyWarningLoggedAfterAnEarlierDegradedPass(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-proxy-warning-rc", Namespace: "test-ns", Generation: 1},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{Deployment: &agentv1alpha1.DeploymentSpec{
				Availability: &agentv1alpha1.AvailabilitySpec{RuntimeClassName: ptr.To("gvisor")},
				CredentialProxy: &agentv1alpha1.CredentialProxySpec{Resources: &corev1.ResourceRequirements{
					// Above the 2Gi default request, so Autopilot's clamp is worth a note.
					Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("3Gi")},
				}},
			}},
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
		},
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(64)}
	req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
	var logged strings.Builder
	ctx := logr.NewContext(context.Background(), funcr.New(func(prefix, args string) { logged.WriteString(args + "\n") }, funcr.Options{}))
	const note = "limits.memory is set without requests.memory"

	for i := range 2 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i+1, err)
		}
	}
	degraded := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, degraded); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	cond := meta.FindStatusCondition(degraded.Status.Conditions, "Ready")
	if degraded.Status.Phase != "Degraded" || cond == nil || cond.Reason != reasonRuntimeClassNotFound {
		t.Fatalf("phase %q, Ready condition %+v; want Degraded on %s", degraded.Status.Phase, cond, reasonRuntimeClassNotFound)
	}
	if degraded.Status.ObservedGeneration != 1 {
		t.Fatalf("status.observedGeneration = %d, want 1 after the RuntimeClass refusal", degraded.Status.ObservedGeneration)
	}
	if got := strings.Count(logged.String(), note); got != 0 {
		t.Fatalf("the note was logged %d times before the proxy step was reached, want none:\n%s", got, logged.String())
	}

	if err := cl.Create(ctx, &nodev1.RuntimeClass{ObjectMeta: metav1.ObjectMeta{Name: "gvisor"}, Handler: "gvisor"}); err != nil {
		t.Fatalf("failed to create the RuntimeClass: %v", err)
	}
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile after the RuntimeClass appeared failed: %v", err)
	}
	if got := strings.Count(logged.String(), note); got != 1 {
		t.Fatalf("the note was logged %d times on the first pass to reach the proxy step, want once:\n%s", got, logged.String())
	}
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile of the same generation failed: %v", err)
	}
	if got := strings.Count(logged.String(), note); got != 1 {
		t.Errorf("the note was logged %d times in all after a further pass of the same generation, want once:\n%s", got, logged.String())
	}
}

func TestPlatformAgentReconciler_Reconcile_NonGitHubRepo(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-nongithub-repo",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						GitRepo: "https://gitlab.com/gke-labs/kube-agents.git",
					},
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "test-project",
				Location:    "us-central1",
				ClusterName: "test-cluster",
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	req := ctrl.Request{
		NamespacedName: types.NamespacedName{
			Name:      "test-agent-nongithub-repo",
			Namespace: "test-ns",
		},
	}
	ctx := context.Background()

	// 1st Reconcile: Adds finalizer
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile 1 failed: %v", err)
	}

	// 2nd Reconcile: Updates status with Degraded condition due to non-GitHub repo
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile 2 failed: %v", err)
	}

	updatedAgent := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updatedAgent); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}

	if updatedAgent.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase Degraded when gitRepo host is non-GitHub, got %q", updatedAgent.Status.Phase)
	}

	degradedCond := meta.FindStatusCondition(updatedAgent.Status.Conditions, "Degraded")
	if degradedCond == nil || degradedCond.Status != metav1.ConditionTrue || degradedCond.Reason != "InvalidGitRepoURL" {
		t.Errorf("expected Degraded condition True with reason InvalidGitRepoURL, got %v", degradedCond)
	}
	if !strings.Contains(degradedCond.Message, "Admission webhook will reject updates to this resource until corrected") {
		t.Errorf("expected Degraded condition message to mention admission webhook rejection, got %q", degradedCond.Message)
	}
}

func TestPlatformAgentReconciler_Reconcile_InvalidGitHubOrg(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-invalid-org",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						Org:     "-invalid-org-",
						GitRepo: "repo",
					},
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "test-project",
				Location:    "us-central1",
				ClusterName: "test-cluster",
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	req := ctrl.Request{
		NamespacedName: types.NamespacedName{
			Name:      "test-agent-invalid-org",
			Namespace: "test-ns",
		},
	}
	ctx := context.Background()

	// 1st Reconcile: Adds finalizer
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile 1 failed: %v", err)
	}

	// 2nd Reconcile: Updates status with Degraded condition due to invalid org
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile 2 failed: %v", err)
	}

	updatedAgent := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updatedAgent); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}

	if updatedAgent.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase Degraded when org is invalid, got %q", updatedAgent.Status.Phase)
	}

	degradedCond := meta.FindStatusCondition(updatedAgent.Status.Conditions, "Degraded")
	if degradedCond == nil || degradedCond.Status != metav1.ConditionTrue || degradedCond.Reason != "InvalidGitRepoURL" {
		t.Fatalf("expected Degraded condition True with reason InvalidGitRepoURL, got %v", degradedCond)
	}
	// The problem list names only the org, so the message has to say that
	// the repository on that forge is withheld too.
	if !strings.Contains(degradedCond.Message, "nor is the repository on a refused forge") {
		t.Errorf("Degraded message does not say the repository on the refused forge is withheld: %q", degradedCond.Message)
	}
}

// One refused entry beside accepted ones degrades the CR, but the accepted
// ones — the gitops repository included — are still seeded, so the message must
// not say GitOps is disabled.
func TestPlatformAgentReconciler_Reconcile_OneRefusedEntryKeepsItsNeighbours(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-one-refused", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub, Namespace: "gke-labs"}},
					Repositories: []agentv1alpha1.RepositorySpec{
						{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps},
						{Forge: "github", Repository: "docs", Namespace: "platform_team", Role: agentv1alpha1.RepositoryRoleContext},
					},
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	ctx := context.Background()
	for i := 1; i <= 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i, err)
		}
	}

	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	degraded := meta.FindStatusCondition(updated.Status.Conditions, "Degraded")
	if degraded == nil || degraded.Status != metav1.ConditionTrue || degraded.Reason != conditionReasonInvalidGitRepoURL {
		t.Fatalf("expected Degraded True/InvalidGitRepoURL, got %v", degraded)
	}
	if strings.Contains(degraded.Message, "GitOps disabled") || !strings.Contains(degraded.Message, "refused entries are not seeded") ||
		strings.Contains(degraded.Message, "no managed repository") {
		t.Errorf("Degraded message must say only the refused entries are left out, got %q", degraded.Message)
	}

	cm := &corev1.ConfigMap{}
	if err := cl.Get(ctx, types.NamespacedName{Name: agent.Name + "-gitops-state", Namespace: agent.Namespace}, cm); err != nil {
		t.Fatalf("failed to get gitops-state ConfigMap: %v", err)
	}
	if !strings.Contains(cm.Data["managed_repos"], "https://github.com/gke-labs/infra") {
		t.Errorf("the accepted gitops repository must still be seeded, managed_repos = %q", cm.Data["managed_repos"])
	}
	if strings.Contains(cm.Data["context_repos"], "docs") {
		t.Errorf("the refused context repository must not be seeded, context_repos = %q", cm.Data["context_repos"])
	}
}

// A refused gitops repository keeps the accepted managed ones out of
// managed_repos too, and the problem list names none of them, so the message
// has to say it.
func TestPlatformAgentReconciler_Reconcile_ARefusedGitOpsRepositorySaysManagedAreWithheld(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-gitops-refused", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub, Namespace: "gke-labs"}},
					Repositories: []agentv1alpha1.RepositorySpec{
						{Forge: "github", Repository: "in fra", Role: agentv1alpha1.RepositoryRoleGitOps},
						{Forge: "github", Repository: "apps", Role: agentv1alpha1.RepositoryRoleManaged},
					},
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
		},
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	ctx := context.Background()
	for i := 1; i <= 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i, err)
		}
	}
	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	degraded := meta.FindStatusCondition(updated.Status.Conditions, "Degraded")
	if degraded == nil || degraded.Reason != conditionReasonInvalidGitRepoURL {
		t.Fatalf("expected Degraded InvalidGitRepoURL, got %v", degraded)
	}
	if !strings.Contains(degraded.Message, "no managed repository is seeded while the gitops repository is refused") {
		t.Errorf("Degraded message does not say the managed repositories are withheld: %q", degraded.Message)
	}
	cm := &corev1.ConfigMap{}
	if err := cl.Get(ctx, types.NamespacedName{Name: agent.Name + "-gitops-state", Namespace: agent.Namespace}, cm); err != nil {
		t.Fatalf("failed to get gitops-state ConfigMap: %v", err)
	}
	if strings.Contains(cm.Data["managed_repos"], "apps") {
		t.Errorf("managed_repos = %q; the managed repository must be withheld", cm.Data["managed_repos"])
	}
}

func TestPlatformAgentReconciler_Reconcile_CorruptManagedRepos(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-corrupt-repos",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						GitRepo: "https://github.com/gke-labs/kube-agents.git",
					},
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "test-project",
				Location:    "us-central1",
				ClusterName: "test-cluster",
			},
		},
	}

	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-corrupt-repos-gitops-state",
			Namespace: "test-ns",
		},
		Data: map[string]string{
			"managed_repos": `[{"type":"github","url":"https://github.com/foo/bar"},]`,
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, cm, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	req := ctrl.Request{
		NamespacedName: types.NamespacedName{
			Name:      "test-agent-corrupt-repos",
			Namespace: "test-ns",
		},
	}
	ctx := context.Background()

	// 1st Reconcile: Adds finalizer
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile 1 failed: %v", err)
	}

	// 2nd Reconcile: Updates status with Degraded condition due to corrupt managed_repos
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile 2 failed: %v", err)
	}

	updatedAgent := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updatedAgent); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}

	if updatedAgent.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase Degraded when managed_repos is corrupt, got %q", updatedAgent.Status.Phase)
	}

	readyCond := meta.FindStatusCondition(updatedAgent.Status.Conditions, "Ready")
	if readyCond == nil || readyCond.Status != metav1.ConditionFalse || readyCond.Reason != "CorruptManagedRepos" {
		t.Errorf("expected Ready condition False with reason CorruptManagedRepos, got %v", readyCond)
	}

	degradedCond := meta.FindStatusCondition(updatedAgent.Status.Conditions, "Degraded")
	if degradedCond == nil || degradedCond.Status != metav1.ConditionTrue || degradedCond.Reason != "CorruptManagedRepos" {
		t.Errorf("expected Degraded condition True with reason CorruptManagedRepos, got %v", degradedCond)
	}
	if !strings.Contains(degradedCond.Message, "Corrupt managed_repos in ConfigMap") {
		t.Errorf("expected Degraded condition message to mention corrupt managed_repos, got %q", degradedCond.Message)
	}

	// Verify recovery: correct the ConfigMap and reconcile again
	cmToUpdate := &corev1.ConfigMap{}
	if err := cl.Get(ctx, types.NamespacedName{Name: cm.Name, Namespace: cm.Namespace}, cmToUpdate); err != nil {
		t.Fatalf("failed to get cm: %v", err)
	}
	cmToUpdate.Data["managed_repos"] = `[{"type":"github","url":"https://github.com/foo/bar"}]`
	if err := cl.Update(ctx, cmToUpdate); err != nil {
		t.Fatalf("failed to update cm: %v", err)
	}

	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile after fix failed: %v", err)
	}

	recoveredAgent := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, recoveredAgent); err != nil {
		t.Fatalf("failed to get recovered agent: %v", err)
	}

	if recoveredAgent.Status.Phase == "Degraded" {
		t.Errorf("expected Status.Phase not to be Degraded after fixing managed_repos, got %q", recoveredAgent.Status.Phase)
	}
	recoveredDegradedCond := meta.FindStatusCondition(recoveredAgent.Status.Conditions, "Degraded")
	if recoveredDegradedCond != nil {
		t.Errorf("expected Degraded condition to be cleared, got %v", recoveredDegradedCond)
	}
}

func findAPIServerEgressRule(netpol *networkingv1.NetworkPolicy) *networkingv1.NetworkPolicyEgressRule {
	if netpol == nil {
		return nil
	}
	for i := range netpol.Spec.Egress {
		for _, p := range netpol.Spec.Egress[i].Ports {
			if p.Port != nil && p.Port.IntVal == 6443 {
				return &netpol.Spec.Egress[i]
			}
		}
	}
	return nil
}

func findDNSEgressRule(netpol *networkingv1.NetworkPolicy) *networkingv1.NetworkPolicyEgressRule {
	if netpol == nil {
		return nil
	}
	for i := range netpol.Spec.Egress {
		for _, p := range netpol.Spec.Egress[i].Ports {
			if p.Port != nil && p.Port.IntVal == 53 {
				return &netpol.Spec.Egress[i]
			}
		}
	}
	return nil
}

func TestBuildNetworkPolicy(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	netpol := buildNetworkPolicy(agent, nil, defaultTestNetpolProfile(), false, "", false)
	if netpol.Name != "test-agent-gateway-netpol" {
		t.Errorf("expected Name 'test-agent-gateway-netpol', got %s", netpol.Name)
	}
	if netpol.Namespace != "test-ns" {
		t.Errorf("expected Namespace 'test-ns', got %s", netpol.Namespace)
	}
	deploy := buildDeployment(agent, "", "", "", "", nil, renderOptions{imageVolumeSupported: false})
	if !reflect.DeepEqual(netpol.Spec.PodSelector.MatchLabels, deploy.Spec.Selector.MatchLabels) {
		t.Errorf("expected PodSelector %v to match Deployment selector labels %v", netpol.Spec.PodSelector.MatchLabels, deploy.Spec.Selector.MatchLabels)
	}
	if len(netpol.Spec.PolicyTypes) != 2 {
		t.Errorf("expected 2 PolicyTypes, got %d", len(netpol.Spec.PolicyTypes))
	}
	if len(netpol.Spec.Ingress) != 5 {
		t.Fatalf("expected 5 Ingress rules (the agent API door, the broker to the audit-report store, the managed-Prometheus collector on the watcher's port and on the chat plugin's, and the dashboard port), got %d", len(netpol.Spec.Ingress))
	}
	if !reflect.DeepEqual(netpol.Spec.Ingress[1], auditReportStoreIngressRule(agent)) {
		t.Errorf("expected the second Ingress rule to be the audit-report store's, got %v", netpol.Spec.Ingress[1])
	}
	if !reflect.DeepEqual(netpol.Spec.Ingress[0], agentAPIIngressRule(agent)) {
		t.Errorf("expected the first Ingress rule to be the agent API door's, got %v", netpol.Spec.Ingress[0])
	}
	if dash := netpol.Spec.Ingress[len(netpol.Spec.Ingress)-1]; len(dash.Ports) != 1 || dash.Ports[0].Port.IntVal != dashboardPort {
		t.Errorf("expected the last Ingress rule to be the dashboard port's when enabled, got %v", dash)
	}
	// The collector's rule: the watcher's metrics port alone, from the
	// gke-gmp-system namespace and nothing narrower, matching the LiteLLM
	// policy's scrape rule for the same collector.
	scrape := netpol.Spec.Ingress[2]
	if len(scrape.Ports) != 1 || scrape.Ports[0].Port == nil || scrape.Ports[0].Port.IntVal != 9095 {
		t.Errorf("expected the collector ingress rule to admit port 9095 alone, got %v", scrape.Ports)
	}
	if len(scrape.From) != 1 || scrape.From[0].NamespaceSelector == nil ||
		scrape.From[0].NamespaceSelector.MatchLabels["kubernetes.io/metadata.name"] != "gke-gmp-system" ||
		scrape.From[0].PodSelector != nil {
		t.Errorf("expected the collector ingress rule to admit every pod in gke-gmp-system, got %v", scrape.From)
	}
	if len(netpol.Spec.Egress) != 11 {
		t.Errorf("expected 11 Egress rules (DNS, LiteLLM Gateway, vLLM Gemma, K8s Control Plane, External HTTPS, GKE OTel Collector, GitHub Token Minter, Hindsight API, shell sandbox sshd, credential broker, A2A bus), got %d", len(netpol.Spec.Egress))
	}

	findEgressRule := func(port int32, peerCheck func(networkingv1.NetworkPolicyPeer) bool) *networkingv1.NetworkPolicyEgressRule {
		for i := range netpol.Spec.Egress {
			for _, p := range netpol.Spec.Egress[i].Ports {
				if p.Port != nil && p.Port.IntVal == port {
					for _, peer := range netpol.Spec.Egress[i].To {
						if peerCheck(peer) {
							return &netpol.Spec.Egress[i]
						}
					}
				}
			}
		}
		return nil
	}

	// 5 peers: the kube-dns and node-local-dns selectors, the NodeLocal DNSCache
	// link-local address, the Cloud DNS resolver at 169.254.169.254, and the one
	// resolved ClusterIP.
	ruleDNS := findEgressRule(53, func(p networkingv1.NetworkPolicyPeer) bool {
		return p.PodSelector != nil && p.PodSelector.MatchLabels["k8s-app"] == "kube-dns"
	})
	if ruleDNS == nil || len(ruleDNS.To) != 5 {
		t.Errorf("expected 5 peers in DNS egress rule")
	}
	if findEgressRule(53, func(p networkingv1.NetworkPolicyPeer) bool {
		return p.IPBlock != nil && p.IPBlock.CIDR == "169.254.169.254/32"
	}) == nil {
		t.Error("the DNS rule does not name 169.254.169.254, so a Cloud DNS for GKE cluster " +
			"cannot resolve and every named destination below becomes unreachable")
	}
	// The gateway pod holds no Google identity, so the metadata server's token
	// paths are closed: nothing admits 169.254.169.254 on 80 (pre-NAT) or the WI
	// daemon on 988 (post-NAT). Only the DNS rule above may name the address.
	for _, port := range []int32{80, 988} {
		if rule := findEgressRule(port, func(p networkingv1.NetworkPolicyPeer) bool {
			return p.IPBlock != nil && (p.IPBlock.CIDR == "169.254.169.254/32" || p.IPBlock.CIDR == "169.254.169.252/32")
		}); rule != nil {
			t.Errorf("the gateway policy admits the metadata server on port %d, a Workload Identity token path", port)
		}
	}
	ruleLiteLLM := findEgressRule(4000, func(p networkingv1.NetworkPolicyPeer) bool {
		return p.PodSelector != nil && p.PodSelector.MatchLabels["app"] == "litellm"
	})
	if ruleLiteLLM == nil || ruleLiteLLM.To[0].PodSelector.MatchLabels["app"] != "litellm" {
		t.Errorf("expected LiteLLM egress rule to match app 'litellm'")
	}
	rulevLLM := findEgressRule(8000, func(p networkingv1.NetworkPolicyPeer) bool {
		return p.PodSelector != nil && p.PodSelector.MatchLabels["app"] == "gemma-server"
	})
	if rulevLLM == nil || rulevLLM.To[0].PodSelector.MatchLabels["app"] != "gemma-server" {
		t.Errorf("expected vLLM Gemma egress rule to match app 'gemma-server'")
	}
	ruleK8s := findEgressRule(6443, func(p networkingv1.NetworkPolicyPeer) bool { return p.IPBlock != nil })
	if ruleK8s == nil || !strings.HasSuffix(ruleK8s.To[0].IPBlock.CIDR, "/32") {
		t.Errorf("expected K8s API server CIDR with /32 suffix")
	}
	ruleHTTPS := findEgressRule(443, func(p networkingv1.NetworkPolicyPeer) bool { return p.IPBlock != nil && p.IPBlock.CIDR == "0.0.0.0/0" })
	if ruleHTTPS == nil || len(ruleHTTPS.To[0].IPBlock.Except) != 5 {
		t.Errorf("expected 5 Except subnets in External HTTPS egress rule")
	}
	ruleOTel := findEgressRule(4317, func(p networkingv1.NetworkPolicyPeer) bool {
		return p.NamespaceSelector != nil && p.NamespaceSelector.MatchLabels["kubernetes.io/metadata.name"] == "gke-managed-otel"
	})
	if ruleOTel == nil || ruleOTel.To[0].NamespaceSelector.MatchLabels["kubernetes.io/metadata.name"] != "gke-managed-otel" {
		t.Errorf("expected GKE OTel Collector egress rule to match namespace 'gke-managed-otel'")
	}
	ruleMinter := findEgressRule(8080, func(p networkingv1.NetworkPolicyPeer) bool {
		return p.PodSelector != nil && p.PodSelector.MatchLabels["app"] == "github-token-minter"
	})
	if ruleMinter == nil || ruleMinter.To[0].PodSelector == nil || ruleMinter.To[0].PodSelector.MatchLabels["app"] != "github-token-minter" {
		t.Errorf("expected GitHub Token Minter egress rule to match app 'github-token-minter'")
	}
	// Both labels, not just the name: the postgresql pod carries
	// app.kubernetes.io/name=hindsight too, and the database is meant to be
	// reachable from the API pod alone (hindsight/networkpolicy.yaml).
	ruleHindsight := findEgressRule(8888, func(p networkingv1.NetworkPolicyPeer) bool {
		return p.PodSelector != nil && p.PodSelector.MatchLabels["app.kubernetes.io/name"] == "hindsight"
	})
	if ruleHindsight == nil || ruleHindsight.To[0].PodSelector.MatchLabels["app.kubernetes.io/component"] != "api" {
		t.Errorf("expected Hindsight egress rule on 8888 to match the api component, not every hindsight pod")
	}
}

func TestBuildNetworkPolicy_DashboardDisabled(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				Hermes: &agentv1alpha1.HermesSpec{
					DashboardEnabled: ptr.To(false),
				},
			},
		},
	}

	netpol := buildNetworkPolicy(agent, nil, defaultTestNetpolProfile(), false, "", false)
	if len(netpol.Spec.Ingress) != 4 {
		t.Fatalf("expected 4 Ingress rules (the agent namespace, the broker to the audit-report store, the managed-Prometheus collector on the watcher's port and on the chat plugin's), got %d", len(netpol.Spec.Ingress))
	}
	if !reflect.DeepEqual(netpol.Spec.Ingress[1], auditReportStoreIngressRule(agent)) {
		t.Errorf("expected the second Ingress rule to be the audit-report store's, got %v", netpol.Spec.Ingress[1])
	}
	for _, rule := range netpol.Spec.Ingress {
		for _, p := range rule.Ports {
			if p.Port != nil && p.Port.IntVal == dashboardPort {
				t.Errorf("a rule admits the dashboard port with the dashboard disabled: %v", rule)
			}
		}
	}
}

// The agent API door (#4235): port 8643 alone, from the web console's pods
// and the pods spec.networkPolicy.agentAPIClients names, and from no other
// pod. 8642, the harness's own loopback port, takes no pod-network traffic,
// so no rule admits it.
func TestTheAgentAPIDoorAdmitsTheWebConsoleAndTheNamedClientsAlone(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"}}
	rule := agentAPIIngressRule(agent)
	if len(rule.Ports) != 1 || rule.Ports[0].Port == nil || rule.Ports[0].Port.IntVal != 8643 {
		t.Fatalf("door ports = %v, want 8643 alone", rule.Ports)
	}
	want := []map[string]string{{"app.kubernetes.io/name": "web-console"}}
	got := func(r networkingv1.NetworkPolicyIngressRule) []map[string]string {
		var out []map[string]string
		for _, p := range r.From {
			if p.NamespaceSelector != nil || p.IPBlock != nil || p.PodSelector == nil ||
				len(p.PodSelector.MatchExpressions) > 0 || len(p.PodSelector.MatchLabels) == 0 {
				t.Fatalf("door peer %+v is not a namespace-local pod selector by labels", p)
			}
			out = append(out, p.PodSelector.MatchLabels)
		}
		return out
	}
	if g := got(rule); !reflect.DeepEqual(g, want) {
		t.Fatalf("door peers with no clients named = %v, want the web console alone", g)
	}

	agent.Spec.NetworkPolicy = &agentv1alpha1.NetworkPolicySpec{AgentAPIClients: []agentv1alpha1.AgentAPIClient{
		{PodLabels: map[string]string{"app": "chat-bridge", "tier": "integration"}},
		{PodLabels: map[string]string{}},
		// Refused by the API server; kept, it would fail the whole policy's apply.
		{PodLabels: map[string]string{"my app": "x"}},
		{PodLabels: map[string]string{"app": "not a value"}},
	}}
	want = append(want, map[string]string{"app": "chat-bridge", "tier": "integration"})
	if g := got(agentAPIIngressRule(agent)); !reflect.DeepEqual(g, want) {
		t.Fatalf("door peers with one client named = %v, want the web console and that client alone", g)
	}

	netpol := buildNetworkPolicy(agent, nil, defaultTestNetpolProfile(), false, "", false)
	for _, r := range netpol.Spec.Ingress {
		for _, p := range r.Ports {
			if p.Port == nil {
				continue
			}
			switch p.Port.IntVal {
			case 8642:
				t.Errorf("a rule admits 8642, the harness's loopback port: %v", r)
			case 8643:
				if !reflect.DeepEqual(got(r), want) {
					t.Errorf("a rule admits 8643 from %v, not the door's peers", got(r))
				}
			}
		}
	}
}

func TestBuildNetworkPolicy_FQDNEnabled(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
			Annotations: map[string]string{
				AnnotationEnableFQDNNetworkPolicy: "true",
			},
		},
	}

	netpol := buildNetworkPolicy(agent, nil, defaultTestNetpolProfile(), true, "", false)
	// Expected 9 Egress rules when FQDN is enabled (external HTTPS 0.0.0.0/0:443 is
	// omitted, and the gateway policy carries no metadata-server rule):
	// 1. Cluster DNS (53)
	// 2. LiteLLM Gateway (80, 4000, 8080)
	// 3. vLLM Gemma Server (80, 8000)
	// 4. Kubernetes API Server (443, 6443, 8443)
	// 5. GKE Managed OpenTelemetry Collector (4317, 4318)
	// 6. GitHub Token Minter (8080)
	// 7. Hindsight memory API (8888)
	// 8. The shell sandbox's sshd (2222)
	// 9. The credential broker, which hosts the chat relay (8765)
	// 10. The A2A bus (4222)
	if len(netpol.Spec.Egress) != 10 {
		t.Errorf("expected 10 Egress rules when FQDN is enabled (external HTTPS omitted), got %d", len(netpol.Spec.Egress))
	}
	for _, egress := range netpol.Spec.Egress {
		for _, peer := range egress.To {
			if peer.IPBlock != nil && peer.IPBlock.CIDR == "0.0.0.0/0" {
				t.Errorf("expected blanket 0.0.0.0/0 egress rule to be omitted when FQDN is enabled")
			}
		}
	}
}

func TestBuildNetworkPolicy_CustomAPIHost(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	netpolIPv4 := buildNetworkPolicy(agent, []string{"10.0.0.5"}, defaultTestNetpolProfile(), false, "", false)
	ruleIPv4 := findAPIServerEgressRule(netpolIPv4)
	if ruleIPv4 == nil || len(ruleIPv4.To) == 0 || ruleIPv4.To[0].IPBlock == nil || ruleIPv4.To[0].IPBlock.CIDR != "10.0.0.5/32" {
		t.Errorf("expected IPv4 CIDR '10.0.0.5/32', got %v", ruleIPv4)
	}

	netpolIPv6 := buildNetworkPolicy(agent, []string{"fd00::1"}, defaultTestNetpolProfile(), false, "", false)
	ruleIPv6 := findAPIServerEgressRule(netpolIPv6)
	if ruleIPv6 == nil || len(ruleIPv6.To) == 0 || ruleIPv6.To[0].IPBlock == nil || ruleIPv6.To[0].IPBlock.CIDR != "fd00::1/128" {
		t.Errorf("expected IPv6 CIDR 'fd00::1/128', got %v", ruleIPv6)
	}
}

func TestBuildNetworkPolicy_InvalidAPIHost(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	tests := []struct {
		name      string
		apiHosts  []string
		wantCIDRs []string
	}{
		{
			name:      "empty list defaults to 10.96.0.1/32",
			apiHosts:  nil,
			wantCIDRs: []string{"10.96.0.1/32"},
		},
		{
			name:      "valid IPv4",
			apiHosts:  []string{"10.0.0.5"},
			wantCIDRs: []string{"10.0.0.5/32"},
		},
		{
			name:      "valid IPv6",
			apiHosts:  []string{"fd00::1"},
			wantCIDRs: []string{"fd00::1/128"},
		},
		{
			name:      "bracket-wrapped IPv6 stripped to valid",
			apiHosts:  []string{"[fd00::1]"},
			wantCIDRs: []string{"fd00::1/128"},
		},
		{
			name:      "hostname falls back to default",
			apiHosts:  []string{"kubernetes.default.svc"},
			wantCIDRs: []string{"10.96.0.1/32"},
		},
		{
			name:      "garbage falls back to default",
			apiHosts:  []string{"not-an-ip"},
			wantCIDRs: []string{"10.96.0.1/32"},
		},
		{
			name:      "multiple endpoints including clusterIP and endpoints",
			apiHosts:  []string{"10.96.0.1", "172.16.0.2", "172.16.0.3"},
			wantCIDRs: []string{"10.96.0.1/32", "172.16.0.2/32", "172.16.0.3/32"},
		},
		{
			name:      "non-canonical CIDRs normalized and deduplicated",
			apiHosts:  []string{"172.16.0.100/24", "172.16.0.0/24"},
			wantCIDRs: []string{"172.16.0.0/24"},
		},
		{
			name:      "overly broad CIDRs rejected",
			apiHosts:  []string{"10.0.0.0/8", "0.0.0.0/0", "::/0", "172.16.0.0/12"},
			wantCIDRs: []string{"172.16.0.0/12"},
		},
		{
			name:      "IPv6 CIDR normalized",
			apiHosts:  []string{"2001:db8:abcd:0012::1/48"},
			wantCIDRs: []string{"2001:db8:abcd::/48"},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			netpol := buildNetworkPolicy(agent, tt.apiHosts, defaultTestNetpolProfile(), false, "", false)
			rule := findAPIServerEgressRule(netpol)
			if rule == nil {
				t.Fatalf("API server egress rule (port 6443) not found in netpol")
			}
			var gotCIDRs []string
			for _, peer := range rule.To {
				if peer.IPBlock != nil {
					gotCIDRs = append(gotCIDRs, peer.IPBlock.CIDR)
				}
			}
			if !reflect.DeepEqual(gotCIDRs, tt.wantCIDRs) {
				t.Errorf("apiHosts=%v: expected CIDRs %v, got %v", tt.apiHosts, tt.wantCIDRs, gotCIDRs)
			}
		})
	}
}

func TestBuildNetworkPolicy_Idempotent(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	np1 := buildNetworkPolicy(agent, []string{"10.0.0.5"}, defaultTestNetpolProfile(), false, "", false)
	np2 := buildNetworkPolicy(agent, []string{"10.0.0.5"}, defaultTestNetpolProfile(), false, "", false)
	if !reflect.DeepEqual(np1.Spec, np2.Spec) {
		t.Errorf("buildNetworkPolicy is not idempotent: consecutive calls produced different specs")
	}
}

func TestBuildNetworkPolicy_ExternalHTTPSExceptList(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}
	netpol := buildNetworkPolicy(agent, nil, defaultTestNetpolProfile(), false, "", false)

	var httpsRule *networkingv1.NetworkPolicyEgressRule
	for i := range netpol.Spec.Egress {
		for _, p := range netpol.Spec.Egress[i].Ports {
			if p.Port != nil && p.Port.IntVal == 443 {
				for _, peer := range netpol.Spec.Egress[i].To {
					if peer.IPBlock != nil && peer.IPBlock.CIDR == "0.0.0.0/0" {
						httpsRule = &netpol.Spec.Egress[i]
					}
				}
			}
		}
	}
	if httpsRule == nil {
		t.Fatal("external HTTPS egress rule not found")
	}

	exceptList := httpsRule.To[0].IPBlock.Except
	requiredExcepts := []string{
		"10.0.0.0/8",
		"172.16.0.0/12",
		"192.168.0.0/16",
		"100.64.0.0/10",
		"169.254.0.0/16",
	}
	for _, required := range requiredExcepts {
		found := false
		for _, e := range exceptList {
			if e == required {
				found = true
				break
			}
		}
		if !found {
			t.Errorf("expected %q in External HTTPS except list, got %v", required, exceptList)
		}
	}

	if len(httpsRule.To) < 2 || httpsRule.To[1].IPBlock == nil || httpsRule.To[1].IPBlock.CIDR != "::/0" {
		t.Fatalf("expected IPv6 ::/0 peer in External HTTPS rule, got %v", httpsRule.To)
	}
	ipv6Excepts := httpsRule.To[1].IPBlock.Except
	for _, req := range []string{"fc00::/7", "fe80::/10", "ff00::/8"} {
		found := false
		for _, e := range ipv6Excepts {
			if e == req {
				found = true
				break
			}
		}
		if !found {
			t.Errorf("expected %q in External HTTPS IPv6 except list, got %v", req, ipv6Excepts)
		}
	}
}

func TestBuildNetworkPolicy_ClusterDNS(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	// 1. IPv4 dynamic DNS clusterIP
	netpolGKE := buildNetworkPolicy(agent, nil, netpolProfile{DNSClusterIPs: []string{"34.118.224.10"}, MetadataDaemonIP: metadataDaemonIP}, false, "", false)
	dnsRuleGKE := findDNSEgressRule(netpolGKE)
	if dnsRuleGKE == nil {
		t.Fatalf("DNS egress rule (port 53) not found in netpolGKE")
	}
	foundExactClusterIP := false
	for _, peer := range dnsRuleGKE.To {
		if peer.IPBlock != nil && peer.IPBlock.CIDR == "34.118.224.10/32" {
			foundExactClusterIP = true
			break
		}
	}
	if !foundExactClusterIP {
		t.Errorf("expected 34.118.224.10/32 exact clusterIP in DNS egress peers")
	}

	// 2. IPv6 dynamic DNS clusterIP
	netpolIPv6 := buildNetworkPolicy(agent, nil, netpolProfile{DNSClusterIPs: []string{"2001:db8::10"}, MetadataDaemonIP: metadataDaemonIP}, false, "", false)
	dnsRuleIPv6 := findDNSEgressRule(netpolIPv6)
	if dnsRuleIPv6 == nil {
		t.Fatalf("DNS egress rule (port 53) not found in netpolIPv6")
	}
	foundIPv6DNS := false
	for _, peer := range dnsRuleIPv6.To {
		if peer.IPBlock != nil && peer.IPBlock.CIDR == "2001:db8::10/128" {
			foundIPv6DNS = true
			break
		}
	}
	if !foundIPv6DNS {
		t.Errorf("expected 2001:db8::10/128 in DNS egress peers for IPv6 clusterIP")
	}

	// 3. Fallback when invalid or empty
	netpolFallback := buildNetworkPolicy(agent, nil, netpolProfile{DNSClusterIPs: []string{"invalid-ip"}, MetadataDaemonIP: metadataDaemonIP}, false, "", false)
	dnsRuleFallback := findDNSEgressRule(netpolFallback)
	if dnsRuleFallback == nil {
		t.Fatalf("DNS egress rule (port 53) not found in netpolFallback")
	}
	foundFallback := false
	for _, peer := range dnsRuleFallback.To {
		if peer.IPBlock != nil && peer.IPBlock.CIDR == "10.96.0.10/32" {
			foundFallback = true
			break
		}
	}
	if !foundFallback {
		t.Errorf("expected fallback 10.96.0.10/32 for invalid DNS clusterIP")
	}

	// 4. Dual-stack: both ClusterIPs reach the port-53 rule.
	// TestResolveNetpolProfile/DiscoveryKubeDNS_DualStack proves the resolver returns
	// two addresses; without this case nothing checked that both survive into the
	// policy, so a read of dnsIPs[0] would leave a dual-stack cluster with IPv4-only
	// DNS egress and a green suite.
	netpolDualStack := buildNetworkPolicy(agent, nil, netpolProfile{DNSClusterIPs: []string{"10.96.0.10", "2001:db8::10"}, MetadataDaemonIP: metadataDaemonIP}, false, "", false)
	dnsRuleDualStack := findDNSEgressRule(netpolDualStack)
	if dnsRuleDualStack == nil {
		t.Fatalf("DNS egress rule (port 53) not found in netpolDualStack")
	}
	wantDualStack := map[string]bool{"10.96.0.10/32": false, "2001:db8::10/128": false}
	for _, peer := range dnsRuleDualStack.To {
		if peer.IPBlock == nil {
			continue
		}
		if _, ok := wantDualStack[peer.IPBlock.CIDR]; ok {
			wantDualStack[peer.IPBlock.CIDR] = true
		}
	}
	for cidr, found := range wantDualStack {
		if !found {
			t.Errorf("expected %s in DNS egress peers for a dual-stack kube-dns", cidr)
		}
	}
}

// The two branches buildNetworkPolicy grew for spec.networkPolicy, tested where
// they are implemented. TestResolveNetpolProfile covers the profile they read;
// nothing covered the policy they build, so deleting either append would have
// shipped green.
func TestBuildNetworkPolicy_ProfileDrivenRules(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	t.Run("AdditionalEgressIsAppended", func(t *testing.T) {
		profile := defaultTestNetpolProfile()
		tcp := corev1.ProtocolTCP
		port := intstr.FromInt32(5432)
		profile.AdditionalEgress = []networkingv1.NetworkPolicyEgressRule{{
			Ports: []networkingv1.NetworkPolicyPort{{Protocol: &tcp, Port: &port}},
			To: []networkingv1.NetworkPolicyPeer{{
				IPBlock: &networkingv1.IPBlock{CIDR: "10.200.0.0/16"},
			}},
		}}

		netpol := buildNetworkPolicy(agent, nil, profile, false, "", false)
		found := false
		for _, rule := range netpol.Spec.Egress {
			for _, peer := range rule.To {
				if peer.IPBlock != nil && peer.IPBlock.CIDR == "10.200.0.0/16" {
					found = true
					if len(rule.Ports) != 1 || rule.Ports[0].Port.IntValue() != 5432 {
						t.Errorf("additional egress rule lost its ports: %+v", rule.Ports)
					}
				}
			}
		}
		if !found {
			t.Errorf("profile.AdditionalEgress was not appended to the generated policy")
		}
	})

	t.Run("TheMetadataDaemonSettingOpensNothing", func(t *testing.T) {
		// The gateway policy carries no metadata-server rule, so the daemon
		// address the profile discovers or suppresses changes nothing in it.
		suppressed := defaultTestNetpolProfile()
		suppressed.MetadataDaemonIP = ""
		suppressed.MetadataDaemonSource = netpolSourceSuppressed

		without := buildNetworkPolicy(agent, nil, suppressed, false, "", false)
		with := buildNetworkPolicy(agent, nil, defaultTestNetpolProfile(), false, "", false)
		if !reflect.DeepEqual(without.Spec.Egress, with.Spec.Egress) {
			t.Errorf("the metadata daemon setting changed the gateway policy; it should open nothing")
		}
	})
}

func TestBuildNetworkPolicy_MetadataDaemonPeers(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	netpol := buildNetworkPolicy(agent, nil, defaultTestNetpolProfile(), false, "", false)

	// The gateway pod holds no Google identity, so neither token path is open: not
	// the pre-NAT link-local address on 80, not the WI daemon on 988.
	for _, port := range []int32{80, 988} {
		for _, cidr := range egressCIDRsForPort(netpol, port) {
			if cidr == "169.254.169.254/32" || cidr == "169.254.169.252/32" {
				t.Errorf("the gateway policy admits the metadata server at %s on port %d", cidr, port)
			}
		}
	}

	// Every port the metadata address is reachable on, across all egress rules: 53
	// only. Under Cloud DNS for GKE the node answers DNS at this address, and the DNS
	// rule names it for that and nothing else; a change that adds any other port
	// here reopens a token path and fails rather than passing review.
	gotPorts := egressPortsForCIDR(netpol, metadataLinkLocalIP+"/32")
	wantPorts := []int32{53}
	if !reflect.DeepEqual(gotPorts, wantPorts) {
		t.Errorf("expected the metadata server reachable on ports %v, got %v", wantPorts, gotPorts)
	}
}

func TestBuildNetworkPolicy_CustomMetadataDaemonPort(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}
	profile := defaultTestNetpolProfile()
	profile.MetadataDaemonPort = 1988

	netpol := buildNetworkPolicy(agent, nil, profile, false, "", false)
	if got := egressCIDRsForPort(netpol, 1988); len(got) != 0 {
		t.Errorf("a custom metadata daemon port opened %v in the gateway policy", got)
	}
	gotPorts := egressPortsForCIDR(netpol, metadataLinkLocalIP+"/32")
	if !reflect.DeepEqual(gotPorts, []int32{53}) {
		t.Errorf("expected the metadata server reachable on port 53 only, got %v", gotPorts)
	}
}

// TestBuildNetworkPolicy_ResolverIsNotDuplicatedByDNSClusterIPs covers the
// operator who reads their Cloud DNS nodes' --cluster-dns and puts that value in
// spec.networkPolicy.dnsClusterIPs. It is the same address the DNS rule already
// grants unconditionally, and the two peers are built by separate
// formatCIDRPeers calls, which dedupe only within themselves.
func TestBuildNetworkPolicy_ResolverIsNotDuplicatedByDNSClusterIPs(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}
	profile := defaultTestNetpolProfile()
	profile.DNSClusterIPs = []string{metadataLinkLocalIP}

	netpol := buildNetworkPolicy(agent, nil, profile, false, "", false)

	occurrences := 0
	for i := range netpol.Spec.Egress {
		if !ruleNamesPort(netpol.Spec.Egress[i], 53) {
			continue
		}
		for _, peer := range netpol.Spec.Egress[i].To {
			if peer.IPBlock != nil && peer.IPBlock.CIDR == metadataLinkLocalIP+"/32" {
				occurrences++
			}
		}
	}
	if occurrences != 1 {
		t.Errorf("expected %s/32 exactly once among the port-53 peers, got %d", metadataLinkLocalIP, occurrences)
	}
}

// egressPortsForCIDR returns the sorted, deduplicated ports every egress rule naming
// cidr as an ipBlock peer opens towards it.
func egressPortsForCIDR(netpol *networkingv1.NetworkPolicy, cidr string) []int32 {
	seen := map[int32]bool{}
	for i := range netpol.Spec.Egress {
		matched := false
		for _, peer := range netpol.Spec.Egress[i].To {
			if peer.IPBlock != nil && peer.IPBlock.CIDR == cidr {
				matched = true
				break
			}
		}
		if !matched {
			continue
		}
		for _, p := range netpol.Spec.Egress[i].Ports {
			if p.Port != nil {
				seen[p.Port.IntVal] = true
			}
			// A range's upper end too: {Port: 53, EndPort: 988} opens the
			// post-NAT token port while Port still reads 53 (see ruleIsDNSOnly).
			if p.EndPort != nil {
				seen[*p.EndPort] = true
			}
		}
	}
	ports := make([]int32, 0, len(seen))
	for p := range seen {
		ports = append(ports, p)
	}
	sort.Slice(ports, func(i, j int) bool { return ports[i] < ports[j] })
	return ports
}

// egressCIDRsForPort returns the ipBlock CIDRs of the first egress rule naming port.
func egressCIDRsForPort(netpol *networkingv1.NetworkPolicy, port int32) []string {
	for i := range netpol.Spec.Egress {
		for _, p := range netpol.Spec.Egress[i].Ports {
			if p.Port == nil || p.Port.IntVal != port {
				continue
			}
			var cidrs []string
			for _, peer := range netpol.Spec.Egress[i].To {
				if peer.IPBlock != nil {
					cidrs = append(cidrs, peer.IPBlock.CIDR)
				}
			}
			return cidrs
		}
	}
	return nil
}

// Pressing the emergency stop has to leave a mark somewhere a human looks. The pod
// stays Ready with the watcher off, so `kubectl describe platformagent` is the only
// place that can distinguish a fleet with no incidents from a fleet that stopped
// looking, and an install left switched off is the failure this condition exists to
// prevent.
func TestPlatformAgentReconciler_Reconcile_EventWatcherDisabledCondition(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-watcher-off",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:    "test-project",
				Location:     "us-central1",
				ClusterName:  "test-cluster",
				EventWatcher: &agentv1alpha1.EventWatcherSpec{Enabled: ptr.To(false)},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{
		Name:      "test-agent-watcher-off",
		Namespace: "test-ns",
	}}
	ctx := context.Background()

	// First adds the finalizer, second writes status.
	for i := 1; i <= 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i, err)
		}
	}

	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}

	cond := meta.FindStatusCondition(updated.Status.Conditions, eventWatcherConditionType)
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != eventWatcherDisabledReason {
		t.Fatalf("expected %s condition False/%s, got %v", eventWatcherConditionType, eventWatcherDisabledReason, cond)
	}
	// The message is what the operator reads at 3am, so it has to name the field
	// rather than only the symptom — nothing else tells them how to undo this.
	if !strings.Contains(cond.Message, "spec.harness.eventWatcher.enabled") {
		t.Errorf("the condition must name the field that turns it back on, got %q", cond.Message)
	}
	// Deliberately off is not degraded. Flipping the phase would make the stop
	// look like a fault and hide a real one behind it.
	if updated.Status.Phase == "Degraded" {
		t.Error("disabling the watcher is a decision, not a degradation")
	}

	// Turning it back on has to clear the condition. A stale one would report an
	// install as blind while it is watching, which is the more dangerous of the
	// two ways to be wrong.
	updated.Spec.Harness.EventWatcher.Enabled = ptr.To(true)
	if err := cl.Update(ctx, updated); err != nil {
		t.Fatalf("failed to re-enable the watcher: %v", err)
	}
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatalf("Reconcile after re-enable failed: %v", err)
	}

	restored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, restored); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	if cond := meta.FindStatusCondition(restored.Status.Conditions, eventWatcherConditionType); cond != nil {
		t.Errorf("expected the %s condition to be removed once watching resumes, got %v", eventWatcherConditionType, cond)
	}
}

// The condition must not exist on an install that never mentions the field, which
// is every install today. A condition present on all of them says nothing, and
// would train readers to ignore the one case it is meant to flag.
func TestPlatformAgentReconciler_Reconcile_NoEventWatcherConditionByDefault(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-watcher-default",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:   "test-project",
				Location:    "us-central1",
				ClusterName: "test-cluster",
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{
		Name:      "test-agent-watcher-default",
		Namespace: "test-ns",
	}}
	ctx := context.Background()

	for i := 1; i <= 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i, err)
		}
	}

	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	if cond := meta.FindStatusCondition(updated.Status.Conditions, eventWatcherConditionType); cond != nil {
		t.Errorf("expected no %s condition on a default install, got %v", eventWatcherConditionType, cond)
	}
}

// A condition already carrying the right Status and Reason must still have its
// text refreshed. The message is the recovery instruction — what a reader of
// `kubectl describe` is told to do to undo the stop — so a release that rewords
// it has to reach installs that are already stopped. Nothing else about such an
// install changes between reconciles, so if the no-op comparison ignored the
// message the old wording would be frozen there forever.
func TestPlatformAgentReconciler_Reconcile_EventWatcherMessageIsRefreshed(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-watcher-stale",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Harness: &agentv1alpha1.HarnessSpec{
				ProjectID:    "test-project",
				Location:     "us-central1",
				ClusterName:  "test-cluster",
				EventWatcher: &agentv1alpha1.EventWatcherSpec{Enabled: ptr.To(false)},
			},
		},
		Status: agentv1alpha1.AgentStatus{
			Conditions: []metav1.Condition{{
				Type:               eventWatcherConditionType,
				Status:             metav1.ConditionFalse,
				Reason:             eventWatcherDisabledReason,
				Message:            "wording from a previous release",
				LastTransitionTime: metav1.Now(),
			}},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{
		Name:      "test-agent-watcher-stale",
		Namespace: "test-ns",
	}}
	ctx := context.Background()

	for i := 1; i <= 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d failed: %v", i, err)
		}
	}

	updated := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, updated); err != nil {
		t.Fatalf("failed to get agent: %v", err)
	}
	cond := meta.FindStatusCondition(updated.Status.Conditions, eventWatcherConditionType)
	if cond == nil {
		t.Fatalf("expected the %s condition to survive, got none", eventWatcherConditionType)
	}
	if cond.Message != eventWatcherDisabledMessage {
		t.Errorf("stale condition message was never refreshed:\n got: %q\nwant: %q", cond.Message, eventWatcherDisabledMessage)
	}
}

func TestResolveAgentPlugins_OptInTargeting(t *testing.T) {
	scheme := setupScheme()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "target-agent",
			Namespace: "test-ns",
		},
	}

	pMatching := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "pmatching", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/p-matching:v1"},
	}
	pOther := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "pother", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "other-agent", Image: "gcr.io/p-other:v1"},
	}
	pEmpty := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "p-empty", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "", Image: "gcr.io/p-empty:v1"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(pMatching, pOther, pEmpty).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	ctx := context.Background()
	matched, err := r.resolveAgentPlugins(ctx, agent)
	if err != nil {
		t.Fatalf("resolveAgentPlugins failed: %v", err)
	}

	if len(matched) != 1 {
		t.Fatalf("expected exactly 1 matched plugin, got %d", len(matched))
	}

	if matched[0].Name != "pmatching" {
		t.Errorf("expected matched plugin 'pmatching', got %s", matched[0].Name)
	}
}

func TestIsImageVolumeSupported(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
	}

	// 1. Nil discovery client fails closed: without a way to confirm the cluster
	// supports ImageVolume, mounting one would have the API server reject the whole
	// Deployment, so the capability is assumed absent.
	if isImageVolumeSupported(nil, agent) {
		t.Errorf("expected isImageVolumeSupported(nil, agent) to be false (fail closed)")
	}

	// 2. Annotation override "true" forces imageVolumeSupported to true
	agentWithAnnotation := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "test-agent",
			Namespace:   "default",
			Annotations: map[string]string{"kubeagents.x-k8s.io/enable-image-volumes": "true"},
		},
	}
	if !isImageVolumeSupported(nil, agentWithAnnotation) {
		t.Errorf("expected annotation override 'true' to return true")
	}
}

func TestUpdatePluginStatuses_NamesAPubsubRouteTheOperatorCannotQualify(t *testing.T) {
	// The adapter's fatal line points the reader at this status; the wiring
	// that puts the route there has to hold at the level the other status
	// tests check.
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "stockout", Namespace: "test-ns"},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: "target-agent", Image: "gcr.io/plugin:v1",
			Config: "platforms:\n  pubsub:\n    enabled: true\n    extra:\n      subscriptions:\n        gke_stockout_alerts:\n          subscription: gke-stockout-alerts-sub\n",
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(plugin).WithStatusSubresource(plugin).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin}, true)

	var updated agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &updated); err != nil {
		t.Fatalf("failed to fetch updated plugin: %v", err)
	}
	cond := meta.FindStatusCondition(updated.Status.Conditions, "Ready")
	if cond == nil || cond.Status != metav1.ConditionTrue {
		t.Fatalf("expected a Ready=True condition, got %+v", cond)
	}
	if !strings.Contains(cond.Message, "spec.harness.projectId is empty") {
		t.Errorf("the refused route is not on the plugin's status: %q", cond.Message)
	}
}

func TestUpdatePluginStatuses_ImageVolumeUnsupported(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "testplugin", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/plugin:v1"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(plugin).
		WithStatusSubresource(plugin).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	ctx := context.Background()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin}, false /* imageVolumeSupported */)

	var updatedPlugin agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &updatedPlugin); err != nil {
		t.Fatalf("failed to fetch updated plugin: %v", err)
	}

	if updatedPlugin.Status.Phase != "Ready" {
		t.Errorf("expected Status.Phase 'Ready', got '%s'", updatedPlugin.Status.Phase)
	}

	cond := meta.FindStatusCondition(updatedPlugin.Status.Conditions, "Ready")
	if cond == nil {
		t.Fatalf("expected 'Ready' status condition to be set")
	}
	if cond.Status != metav1.ConditionTrue {
		t.Errorf("expected condition Status True, got %s", cond.Status)
	}
	if cond.Reason != "Applied" {
		t.Errorf("expected condition Reason 'Applied', got '%s'", cond.Reason)
	}
	if !strings.Contains(cond.Message, "init container") {
		t.Errorf("expected condition Message to mention init container staging, got '%s'", cond.Message)
	}
}

func TestUpdatePluginStatuses_TargetAgentsDeduplication(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "testplugin", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/plugin:v1"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(plugin).
		WithStatusSubresource(plugin).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	ctx := context.Background()
	// Call updatePluginStatuses multiple times for the same agent
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin}, true)
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin}, true)

	var updatedPlugin agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &updatedPlugin); err != nil {
		t.Fatalf("failed to fetch updated plugin: %v", err)
	}

	targetCount := 0
	for _, target := range updatedPlugin.Status.TargetAgents {
		if target == "target-agent" {
			targetCount++
		}
	}
	if targetCount != 1 {
		t.Errorf("expected 'target-agent' in Status.TargetAgents exactly once, got %d times (%v)", targetCount, updatedPlugin.Status.TargetAgents)
	}
}

func TestUpdatePluginStatuses_DuplicatePluginName(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "sessionstore", Namespace: "test-ns"}, // Normalizes onto built-in "session_store"
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/plugin:v1"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(plugin).
		WithStatusSubresource(plugin).
		Build()

	r := &PlatformAgentReconciler{
		Client: cl,
		Scheme: scheme,
	}

	ctx := context.Background()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin}, true)

	var updatedPlugin agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &updatedPlugin); err != nil {
		t.Fatalf("failed to fetch updated plugin: %v", err)
	}

	if updatedPlugin.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase 'Degraded', got '%s'", updatedPlugin.Status.Phase)
	}

	cond := meta.FindStatusCondition(updatedPlugin.Status.Conditions, "Ready")
	if cond == nil {
		t.Fatalf("expected 'Ready' status condition to be set")
	}
	if cond.Status != metav1.ConditionFalse {
		t.Errorf("expected condition Status False, got %s", cond.Status)
	}
	if cond.Reason != "DuplicatePluginName" {
		t.Errorf("expected condition Reason 'DuplicatePluginName', got '%s'", cond.Reason)
	}
}

type fakeVersionDiscovery struct {
	discovery.DiscoveryInterface
	ver       *version.Info
	groups    *metav1.APIGroupList
	resources map[string]*metav1.APIResourceList
}

func (f *fakeVersionDiscovery) ServerVersion() (*version.Info, error) {
	return f.ver, nil
}

func (f *fakeVersionDiscovery) ServerGroups() (*metav1.APIGroupList, error) {
	if f.groups != nil {
		return f.groups, nil
	}
	if f.resources != nil {
		groupsMap := make(map[string][]metav1.GroupVersionForDiscovery)
		for gvStr := range f.resources {
			parts := strings.Split(gvStr, "/")
			if len(parts) == 2 {
				group := parts[0]
				version := parts[1]
				groupsMap[group] = append(groupsMap[group], metav1.GroupVersionForDiscovery{
					GroupVersion: gvStr,
					Version:      version,
				})
			}
		}
		var groups []metav1.APIGroup
		for gName, gvList := range groupsMap {
			groups = append(groups, metav1.APIGroup{
				Name:             gName,
				Versions:         gvList,
				PreferredVersion: gvList[0],
			})
		}
		return &metav1.APIGroupList{Groups: groups}, nil
	}
	return &metav1.APIGroupList{}, nil
}

func (f *fakeVersionDiscovery) ServerResourcesForGroupVersion(groupVersion string) (*metav1.APIResourceList, error) {
	if f.resources != nil {
		if rl, ok := f.resources[groupVersion]; ok {
			return rl, nil
		}
	}
	return &metav1.APIResourceList{GroupVersion: groupVersion}, nil
}

func TestIsImageVolumeSupported_DiscoveryVersion(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
	}

	// 1. Server version < 1.35 returns false
	dcOld := &fakeVersionDiscovery{ver: &version.Info{Major: "1", Minor: "31"}}
	if isImageVolumeSupported(dcOld, agent) {
		t.Errorf("expected isImageVolumeSupported to return false for K8s 1.31")
	}

	dc34 := &fakeVersionDiscovery{ver: &version.Info{Major: "1", Minor: "34+"}}
	if isImageVolumeSupported(dc34, agent) {
		t.Errorf("expected isImageVolumeSupported to return false for K8s 1.34+")
	}

	// 2. Server version >= 1.35 returns true
	dc35 := &fakeVersionDiscovery{ver: &version.Info{Major: "1", Minor: "35"}}
	if !isImageVolumeSupported(dc35, agent) {
		t.Errorf("expected isImageVolumeSupported to return true for K8s 1.35")
	}

	dcNew := &fakeVersionDiscovery{ver: &version.Info{Major: "1", Minor: "36+"}}
	if !isImageVolumeSupported(dcNew, agent) {
		t.Errorf("expected isImageVolumeSupported to return true for K8s 1.36+")
	}

	// 3. Annotation override "true" on K8s < 1.35 returns true
	agentEnableAnnot := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "test-agent",
			Namespace:   "default",
			Annotations: map[string]string{"kubeagents.x-k8s.io/enable-image-volumes": "true"},
		},
	}
	if !isImageVolumeSupported(dcOld, agentEnableAnnot) {
		t.Errorf("expected annotation override 'true' to force isImageVolumeSupported to true even on K8s 1.31")
	}

	// 4. Annotation override "false" on K8s >= 1.35 returns false
	agentDisableAnnot := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "test-agent",
			Namespace:   "default",
			Annotations: map[string]string{"kubeagents.x-k8s.io/enable-image-volumes": "false"},
		},
	}
	if isImageVolumeSupported(dc35, agentDisableAnnot) {
		t.Errorf("expected annotation override 'false' to force isImageVolumeSupported to false even on K8s 1.35")
	}

	// 5. Server version >= 1.35 on GKE Standard returns true (natively supported even with auto.gke.io allowlists)
	dcGKEStandard := &fakeVersionDiscovery{
		ver: &version.Info{Major: "1", Minor: "35", GitVersion: "v1.35.7-gke.1027000"},
		resources: map[string]*metav1.APIResourceList{
			"auto.gke.io/v1": {
				GroupVersion: "auto.gke.io/v1",
				APIResources: []metav1.APIResource{{Name: "workloadallowlists"}},
			},
		},
	}
	if !isImageVolumeSupported(dcGKEStandard, agent) {
		t.Errorf("expected isImageVolumeSupported to return true on GKE Standard >= 1.35")
	}

	// 6. GKE Autopilot returns false (falls back to initContainer staging)
	dcGKEAutopilot := &fakeVersionDiscovery{
		ver: &version.Info{Major: "1", Minor: "35", GitVersion: "v1.35.7-gke.1027000"},
		resources: map[string]*metav1.APIResourceList{
			"auto.gke.io/v1": {
				GroupVersion: "auto.gke.io/v1",
				APIResources: []metav1.APIResource{{Name: "allowlistedworkloads"}},
			},
		},
	}
	if isImageVolumeSupported(dcGKEAutopilot, agent) {
		t.Errorf("expected isImageVolumeSupported to return false on GKE Autopilot (falls back to initContainer staging)")
	}

	// 7. Annotation override "true" on GKE Autopilot forces isImageVolumeSupported to true
	if !isImageVolumeSupported(dcGKEAutopilot, agentEnableAnnot) {
		t.Errorf("expected annotation override 'true' to force isImageVolumeSupported to true on GKE Autopilot")
	}
}

func TestResolveAgentPlugins_MissingCRDGracefulHandling(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}

	// Intercept List call for AgentPluginList and return NoKindMatchError (simulating missing CRD)
	interceptedClient := fake.NewClientBuilder().
		WithScheme(scheme).
		WithInterceptorFuncs(interceptor.Funcs{
			List: func(ctx context.Context, client client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
				if _, ok := list.(*agentv1alpha1.AgentPluginList); ok {
					return &meta.NoKindMatchError{GroupKind: schema.GroupKind{Group: "kubeagents.x-k8s.io", Kind: "AgentPlugin"}}
				}
				return client.List(ctx, list, opts...)
			},
		}).
		Build()

	r := &PlatformAgentReconciler{
		Client: interceptedClient,
		Scheme: scheme,
	}

	ctx := context.Background()
	plugins, err := r.resolveAgentPlugins(ctx, agent)
	if err != nil {
		t.Fatalf("expected no error when AgentPlugin CRD is not installed on cluster, got: %v", err)
	}

	if len(plugins) != 0 {
		t.Errorf("expected 0 plugins when CRD is missing, got %d", len(plugins))
	}
}

func TestIsCRDNotInstalledError(t *testing.T) {
	if isCRDNotInstalledError(nil) {
		t.Errorf("expected false for nil error")
	}
	if !isCRDNotInstalledError(&meta.NoKindMatchError{GroupKind: schema.GroupKind{Group: "kubeagents.x-k8s.io", Kind: "AgentPlugin"}}) {
		t.Errorf("expected true for NoKindMatchError")
	}
	if !isCRDNotInstalledError(errors.NewNotFound(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentplugins"}, "")) {
		t.Errorf("expected true for NotFound error")
	}
	if !isCRDNotInstalledError(fmt.Errorf("no matches for kind \"AgentPlugin\" in version \"kubeagents.x-k8s.io/v1alpha1\"")) {
		t.Errorf("expected true for 'no matches for kind' error string")
	}
}

// erroringDiscovery simulates an API server that cannot be reached for version discovery.
type erroringDiscovery struct {
	discovery.DiscoveryInterface
}

func (e *erroringDiscovery) ServerVersion() (*version.Info, error) {
	return nil, fmt.Errorf("connection refused")
}

func TestIsImageVolumeSupported_FailsClosed(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
	}

	// A discovery error must not be read as "supported": attaching an ImageVolume the
	// cluster cannot honour makes the API server reject the whole Deployment.
	if isImageVolumeSupported(&erroringDiscovery{}, agent) {
		t.Errorf("expected false when ServerVersion() returns an error")
	}

	// An unparseable version is equally inconclusive.
	garbled := &fakeVersionDiscovery{ver: &version.Info{Major: "v-one", Minor: "thirty"}}
	if isImageVolumeSupported(garbled, agent) {
		t.Errorf("expected false when the server version cannot be parsed")
	}

	// The annotation is an explicit override and still wins over a failed probe.
	agentOverride := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "test-agent",
			Namespace:   "default",
			Annotations: map[string]string{"kubeagents.x-k8s.io/enable-image-volumes": "true"},
		},
	}
	if !isImageVolumeSupported(&erroringDiscovery{}, agentOverride) {
		t.Errorf("expected annotation override 'true' to win over a failed discovery probe")
	}
}

// countingDiscovery records how many times ServerVersion() is called.
type countingDiscovery struct {
	discovery.DiscoveryInterface
	calls int
}

func (c *countingDiscovery) ServerVersion() (*version.Info, error) {
	c.calls++
	return &version.Info{Major: "1", Minor: "35"}, nil
}

func (c *countingDiscovery) ServerGroups() (*metav1.APIGroupList, error) {
	return &metav1.APIGroupList{}, nil
}

func TestImageVolumeSupported_CachesDiscovery(t *testing.T) {
	dc := &countingDiscovery{}
	r := &PlatformAgentReconciler{DiscoveryClient: dc}
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
	}

	for i := 0; i < 5; i++ {
		if !r.imageVolumeSupported(agent) {
			t.Fatalf("expected image volumes to be supported on 1.35")
		}
	}
	if dc.calls != 1 {
		t.Errorf("expected ServerVersion() to be called once and cached, got %d calls", dc.calls)
	}

	// Annotation overrides are still evaluated per call, not frozen by the cache.
	agentOff := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "test-agent",
			Namespace:   "default",
			Annotations: map[string]string{"kubeagents.x-k8s.io/enable-image-volumes": "false"},
		},
	}
	if r.imageVolumeSupported(agentOff) {
		t.Errorf("expected annotation 'false' to disable image volumes despite the cached cluster capability")
	}
}

func TestUpdatePluginStatuses_InvalidPluginName(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	// Hyphens are rejected by the CRD, but an object stored before that rule existed
	// must degrade with a clear reason rather than produce an unmountable pod spec.
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "legacy-hyphen-name", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/plugin:v1"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(plugin).
		WithStatusSubresource(plugin).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin}, true)

	var updated agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &updated); err != nil {
		t.Fatalf("failed to fetch updated plugin: %v", err)
	}
	if updated.Status.Phase != "Degraded" {
		t.Errorf("expected Phase 'Degraded', got '%s'", updated.Status.Phase)
	}
	cond := meta.FindStatusCondition(updated.Status.Conditions, "Ready")
	if cond == nil || cond.Reason != "InvalidPluginName" {
		t.Errorf("expected Reason 'InvalidPluginName', got %+v", cond)
	}
}

func TestUpdatePluginStatuses_RepeatedNameIsDegraded(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	// Defensive guard: object names are unique per namespace, so the resolver cannot
	// normally hand the same identifier over twice. This asserts the guard is keyed
	// correctly if it ever does — it previously wrote seenNames under the raw name and
	// read it under the normalized one, so the second entry was silently accepted.
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "stockout", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/a:v1"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(plugin).
		WithStatusSubresource(plugin).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	first := plugin.DeepCopy()
	second := plugin.DeepCopy()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{first, second}, true)

	if first.Status.Phase != "Ready" {
		t.Errorf("expected first occurrence Phase 'Ready', got '%s'", first.Status.Phase)
	}
	if second.Status.Phase != "Degraded" {
		t.Errorf("expected repeated occurrence Phase 'Degraded', got '%s'", second.Status.Phase)
	}
	cond := meta.FindStatusCondition(second.Status.Conditions, "Ready")
	if cond == nil || cond.Reason != "DuplicatePluginName" {
		t.Errorf("expected repeated occurrence Reason 'DuplicatePluginName', got %+v", cond)
	}
}

func TestNormalizePluginName_CollidesWithBuiltIn(t *testing.T) {
	// The reachable collision case: a CRD-valid name that normalizes onto a built-in
	// whose own name carries underscores.
	if !IsBuiltInPlugin("sessionstore") {
		t.Errorf("expected 'sessionstore' to be recognised as the built-in 'session_store'")
	}
	if !IsBuiltInPlugin("toolcallaudit") {
		t.Errorf("expected 'toolcallaudit' to be recognised as the built-in 'tool_call_audit'")
	}
	if IsBuiltInPlugin("stockouthandler") {
		t.Errorf("did not expect 'stockouthandler' to be treated as a built-in")
	}
}

func TestIsValidPluginName(t *testing.T) {
	valid := []string{"a", "stockout", "stockouthandler", "e2eplugin", "plugin9"}
	for _, n := range valid {
		if !isValidPluginName(n) {
			t.Errorf("expected %q to be a valid plugin name", n)
		}
	}
	invalid := []string{
		"",                      // empty
		"stockout-handler",      // hyphen: not importable as a module
		"stockout_handler",      // underscore: not a legal object name
		"my.plugin",             // dot: not a legal volume-name label
		"Stockout",              // uppercase
		"9lives",                // leading digit
		strings.Repeat("a", 57), // exceeds the 56-char volume-name budget
	}
	for _, n := range invalid {
		if isValidPluginName(n) {
			t.Errorf("expected %q to be rejected as a plugin name", n)
		}
	}
}

func TestUpdatePluginStatuses_NoWriteWhenUnchanged(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "stableplugin", Namespace: "test-ns", Generation: 3},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/plugin:v1"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(plugin).
		WithStatusSubresource(plugin).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin}, true)
	var afterFirst agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &afterFirst); err != nil {
		t.Fatalf("get after first: %v", err)
	}
	if afterFirst.Status.ObservedGeneration != 3 {
		t.Errorf("expected ObservedGeneration 3, got %d", afterFirst.Status.ObservedGeneration)
	}
	if afterFirst.Status.LastUpdated == nil {
		t.Errorf("expected LastUpdated to be stamped on the first write")
	}
	rvFirst := afterFirst.ResourceVersion

	// A second pass reaching the same conclusion must not write. A write here would
	// re-enqueue the agent through the AgentPlugin watch on every reconcile.
	fresh := afterFirst.DeepCopy()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{fresh}, true)

	var afterSecond agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &afterSecond); err != nil {
		t.Fatalf("get after second: %v", err)
	}
	if afterSecond.ResourceVersion != rvFirst {
		t.Errorf("expected no second status write (resourceVersion %s), got %s", rvFirst, afterSecond.ResourceVersion)
	}

	// A genuine change (message updated to reflect init container staging) must still be written.
	changed := afterSecond.DeepCopy()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{changed}, false /* imageVolumeSupported */)
	var afterThird agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &afterThird); err != nil {
		t.Fatalf("get after third: %v", err)
	}
	if afterThird.ResourceVersion == rvFirst {
		t.Errorf("expected a status write when the condition changes, resourceVersion unchanged at %s", rvFirst)
	}
	if afterThird.Status.Phase != "Ready" {
		t.Errorf("expected Phase 'Ready', got '%s'", afterThird.Status.Phase)
	}
}

// flakyDiscovery fails the first n ServerVersion calls, then succeeds.
type flakyDiscovery struct {
	discovery.DiscoveryInterface
	failures int
	calls    int
}

func (f *flakyDiscovery) ServerVersion() (*version.Info, error) {
	f.calls++
	if f.calls <= f.failures {
		return nil, fmt.Errorf("apiserver unreachable")
	}
	return &version.Info{Major: "1", Minor: "35"}, nil
}

func (f *flakyDiscovery) ServerGroups() (*metav1.APIGroupList, error) {
	return &metav1.APIGroupList{}, nil
}

func TestImageVolumeSupported_TransientFailureIsNotCached(t *testing.T) {
	// A discovery error means "unknown", and unknown fails closed for that pass. It must
	// not be remembered: caching it would pin every plugin to Degraded until the operator
	// restarts, just because the API server blinked during the first reconcile.
	dc := &flakyDiscovery{failures: 2}
	r := &PlatformAgentReconciler{DiscoveryClient: dc}
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "default"},
	}

	if r.imageVolumeSupported(agent) {
		t.Errorf("expected false while discovery is failing (fail closed)")
	}
	if r.imageVolumeSupported(agent) {
		t.Errorf("expected false on the second failing probe")
	}
	if !r.imageVolumeSupported(agent) {
		t.Errorf("expected true once discovery recovers; the failed probe must not be cached")
	}
	if dc.calls != 3 {
		t.Errorf("expected the probe to be retried until authoritative, got %d calls", dc.calls)
	}

	// Once authoritative, the answer is cached and discovery is not called again.
	if !r.imageVolumeSupported(agent) {
		t.Errorf("expected cached true")
	}
	if dc.calls != 3 {
		t.Errorf("expected no further discovery calls after an authoritative answer, got %d", dc.calls)
	}
}

// newPluginPod builds an agent gateway pod whose platform-agent container is stuck
// pulling image, mirroring how an unpullable OCI image volume surfaces on a real cluster.
func newPluginPod(agentName, namespace, image, reason string) *corev1.Pod {
	return &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      agentName + "-gateway-abc123",
			Namespace: namespace,
			Labels:    map[string]string{"app": agentName + "-gateway"},
		},
		Status: corev1.PodStatus{
			Phase: corev1.PodPending,
			ContainerStatuses: []corev1.ContainerStatus{{
				Name: "platform-agent",
				State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{
					Reason:  reason,
					Message: fmt.Sprintf("Back-off pulling image %q: ErrImagePull", image),
				}},
			}},
		},
	}
}

func TestUpdatePluginStatuses_ImagePullFailureIsReported(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	badImage := "gcr.io/proj/missing:v1"
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "badplugin", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: badImage},
	}
	// A second plugin whose image pulls fine must not be blamed for the first one's failure.
	healthy := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "goodplugin", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/proj/fine:v1"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(plugin, healthy, newPluginPod("target-agent", "test-ns", badImage, "ImagePullBackOff")).
		WithStatusSubresource(plugin, healthy).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin, healthy}, true)

	var bad, good agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: "badplugin", Namespace: "test-ns"}, &bad); err != nil {
		t.Fatalf("get badplugin: %v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Name: "goodplugin", Namespace: "test-ns"}, &good); err != nil {
		t.Fatalf("get goodplugin: %v", err)
	}

	if bad.Status.Phase != "Degraded" {
		t.Errorf("expected failing plugin Phase 'Degraded', got %q", bad.Status.Phase)
	}
	cond := meta.FindStatusCondition(bad.Status.Conditions, "Ready")
	if cond == nil || cond.Reason != "ImagePullFailed" {
		t.Fatalf("expected Reason 'ImagePullFailed', got %+v", cond)
	}
	if !strings.Contains(cond.Message, badImage) {
		t.Errorf("expected the failing image in the message, got %q", cond.Message)
	}
	if good.Status.Phase != "Ready" {
		t.Errorf("expected unaffected plugin to stay Ready, got %q", good.Status.Phase)
	}
}

func TestUpdatePluginStatuses_StagingFailureIsReported(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	failingPlugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "failstage", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/proj/plugin:v1"},
	}
	healthyPlugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "okstage", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/proj/plugin:v2"},
	}

	stagingContainerName := buildPluginStagingContainerName("failstage")
	okContainerName := buildPluginStagingContainerName("okstage")

	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "target-agent-gateway-xyz",
			Namespace: "test-ns",
			Labels:    map[string]string{"app": "target-agent-gateway"},
		},
		Spec: operatorStagingPodSpec(failingPlugin, healthyPlugin),
		Status: corev1.PodStatus{
			Phase: corev1.PodPending,
			InitContainerStatuses: []corev1.ContainerStatus{
				{
					Name: stagingContainerName,
					State: corev1.ContainerState{
						Terminated: &corev1.ContainerStateTerminated{
							ExitCode: 1,
							Reason:   "Error",
						},
					},
				},
				{
					Name: okContainerName,
					State: corev1.ContainerState{
						Running: &corev1.ContainerStateRunning{},
					},
				},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(failingPlugin, healthyPlugin, pod).
		WithStatusSubresource(failingPlugin, healthyPlugin).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{failingPlugin, healthyPlugin}, false)

	var bad, good agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: "failstage", Namespace: "test-ns"}, &bad); err != nil {
		t.Fatalf("get bad plugin: %v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Name: "okstage", Namespace: "test-ns"}, &good); err != nil {
		t.Fatalf("get good plugin: %v", err)
	}

	if bad.Status.Phase != "Degraded" {
		t.Errorf("expected failing staging plugin Phase 'Degraded', got %q", bad.Status.Phase)
	}
	cond := meta.FindStatusCondition(bad.Status.Conditions, "Ready")
	if cond == nil || cond.Reason != "StagingFailed" {
		t.Fatalf("expected Reason 'StagingFailed', got %+v", cond)
	}
	if !strings.Contains(cond.Message, "staging init container exited with code 1") {
		t.Errorf("expected exit code 1 in condition message, got %q", cond.Message)
	}
	if good.Status.Phase != "Ready" {
		t.Errorf("expected healthy staging plugin Phase 'Ready', got %q", good.Status.Phase)
	}
}

func TestUpdatePluginStatuses_StagingFailure_MissingShell(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "scratchplugin", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "example.com/scratch:v1"},
	}

	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "target-agent-gateway-abc",
			Namespace: "test-ns",
			Labels:    map[string]string{"app": "target-agent-gateway"},
		},
		Spec: operatorStagingPodSpec(plugin),
		Status: corev1.PodStatus{
			Phase: corev1.PodPending,
			InitContainerStatuses: []corev1.ContainerStatus{
				{
					Name: buildPluginStagingContainerName(plugin.Name),
					State: corev1.ContainerState{
						Waiting: &corev1.ContainerStateWaiting{
							Reason:  "CrashLoopBackOff",
							Message: "back-off 10s restarting failed container",
						},
					},
					LastTerminationState: corev1.ContainerState{
						Terminated: &corev1.ContainerStateTerminated{
							ExitCode: 127,
							Reason:   "ContainerCannotRun",
							Message:  "OCI runtime exec failed: exec: \"/bin/sh\": stat /bin/sh: no such file or directory",
						},
					},
				},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(plugin, pod).
		WithStatusSubresource(plugin).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin}, false)

	var result agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &result); err != nil {
		t.Fatalf("get plugin: %v", err)
	}

	if result.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase 'Degraded', got %q", result.Status.Phase)
	}
	cond := meta.FindStatusCondition(result.Status.Conditions, "Ready")
	if cond == nil || cond.Reason != "StagingFailed" {
		t.Fatalf("expected Reason 'StagingFailed', got %+v", cond)
	}
	if !strings.Contains(cond.Message, "may be outdated or missing /bin/sh") {
		t.Errorf("expected diagnostic message indicating missing /bin/sh, got %q", cond.Message)
	}
}

func TestUpdatePluginStatuses_StagingFailure_RunContainerError_MissingShell(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "badplugin", Namespace: "test-ns"},
		Spec: agentv1alpha1.AgentPluginSpec{
			AgentRef: "target-agent",
			Image:    "registry.k8s.io/pause:3.9",
		},
	}

	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "target-agent-gateway-xyz",
			Namespace: "test-ns",
			Labels:    map[string]string{"app": "target-agent-gateway"},
		},
		Spec: operatorStagingPodSpec(plugin),
		Status: corev1.PodStatus{
			Phase: corev1.PodPending,
			InitContainerStatuses: []corev1.ContainerStatus{
				{
					Name: buildPluginStagingContainerName(plugin.Name),
					State: corev1.ContainerState{
						Waiting: &corev1.ContainerStateWaiting{
							Reason:  "RunContainerError",
							Message: "OCI runtime start failed: starting container: creating process: failed to load /bin/sh: no such file or directory",
						},
					},
				},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(plugin, pod).
		WithStatusSubresource(plugin).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	r.updatePluginStatuses(ctx, agent, []*agentv1alpha1.AgentPlugin{plugin}, false)

	var result agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: plugin.Name, Namespace: plugin.Namespace}, &result); err != nil {
		t.Fatalf("get plugin: %v", err)
	}

	if result.Status.Phase != "Degraded" {
		t.Errorf("expected Status.Phase 'Degraded', got %q", result.Status.Phase)
	}
	cond := meta.FindStatusCondition(result.Status.Conditions, "Ready")
	if cond == nil || cond.Reason != "StagingFailed" {
		t.Fatalf("expected Reason 'StagingFailed', got %+v", cond)
	}
	if !strings.Contains(cond.Message, "may be outdated or missing /bin/sh") {
		t.Errorf("expected diagnostic message indicating missing /bin/sh, got %q", cond.Message)
	}
}

func TestDetectPluginImageFailures_IgnoresUnrelatedPullFailures(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	plugin := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "myplugin", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/proj/plugin:v1"},
	}
	// The agent's own image is failing, not the plugin's. Blaming the plugin would send
	// whoever is debugging in the wrong direction.
	pod := newPluginPod("target-agent", "test-ns", "gcr.io/proj/platform-agent:v9", "ErrImagePull")

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(plugin, pod).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	failures := r.detectPluginImageFailures(context.Background(), agent, []*agentv1alpha1.AgentPlugin{plugin})
	if len(failures) != 0 {
		t.Errorf("expected no plugin blamed for the agent image failing, got %v", failures)
	}
}

func TestMarkOrphanedPlugins(t *testing.T) {
	scheme := setupScheme()
	orphan := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "orphanplugin", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "typoed-agent", Image: "gcr.io/proj/p:v1"},
	}
	other := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "otherplugin", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "real-agent", Image: "gcr.io/proj/p:v1"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(orphan, other).
		WithStatusSubresource(orphan, other).
		Build()

	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	r.markOrphanedPlugins(ctx, "test-ns", "typoed-agent")

	var got, untouched agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: "orphanplugin", Namespace: "test-ns"}, &got); err != nil {
		t.Fatalf("get orphan: %v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Name: "otherplugin", Namespace: "test-ns"}, &untouched); err != nil {
		t.Fatalf("get other: %v", err)
	}

	if got.Status.Phase != "Degraded" {
		t.Errorf("expected orphan Phase 'Degraded', got %q", got.Status.Phase)
	}
	cond := meta.FindStatusCondition(got.Status.Conditions, "Ready")
	if cond == nil || cond.Reason != "AgentNotFound" {
		t.Fatalf("expected Reason 'AgentNotFound', got %+v", cond)
	}
	// Plugins targeting a different agent must not be touched by this sweep.
	if untouched.Status.Phase != "" {
		t.Errorf("expected plugin for a different agent to be left alone, got phase %q", untouched.Status.Phase)
	}
}

func TestMarkOrphanedPlugins_IsIdempotent(t *testing.T) {
	scheme := setupScheme()
	orphan := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "orphanplugin", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "typoed-agent", Image: "gcr.io/proj/p:v1"},
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).WithObjects(orphan).WithStatusSubresource(orphan).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	r.markOrphanedPlugins(ctx, "test-ns", "typoed-agent")
	var first agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: "orphanplugin", Namespace: "test-ns"}, &first); err != nil {
		t.Fatalf("get: %v", err)
	}
	rv := first.ResourceVersion

	r.markOrphanedPlugins(ctx, "test-ns", "typoed-agent")
	var second agentv1alpha1.AgentPlugin
	if err := cl.Get(ctx, types.NamespacedName{Name: "orphanplugin", Namespace: "test-ns"}, &second); err != nil {
		t.Fatalf("get: %v", err)
	}
	if second.ResourceVersion != rv {
		t.Errorf("expected no repeat write for an unchanged orphan, resourceVersion %s -> %s", rv, second.ResourceVersion)
	}
}

func TestPluginStatusNeedsRecheck(t *testing.T) {
	ready := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "p1"},
		Status: agentv1alpha1.AgentPluginStatus{Conditions: []metav1.Condition{
			{Type: "Ready", Status: metav1.ConditionTrue, Reason: "Applied"},
		}},
	}
	pullFailed := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "p2"},
		Status: agentv1alpha1.AgentPluginStatus{Conditions: []metav1.Condition{
			{Type: "Ready", Status: metav1.ConditionFalse, Reason: "ImagePullFailed"},
		}},
	}
	terminal := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "p3"},
		Status: agentv1alpha1.AgentPluginStatus{Conditions: []metav1.Condition{
			{Type: "Ready", Status: metav1.ConditionFalse, Reason: "InvalidPluginName"},
		}},
	}

	cases := []struct {
		name       string
		plugins    []*agentv1alpha1.AgentPlugin
		agentReady bool
		want       bool
	}{
		{"no plugins never requeues", nil, false, false},
		{"agent still converging", []*agentv1alpha1.AgentPlugin{ready}, false, true},
		{"settled and ready", []*agentv1alpha1.AgentPlugin{ready}, true, false},
		{"pull failure keeps watching for recovery", []*agentv1alpha1.AgentPlugin{pullFailed}, true, true},
		{"terminal misconfiguration settles", []*agentv1alpha1.AgentPlugin{terminal}, true, false},
	}
	for _, tc := range cases {
		if got := pluginStatusNeedsRecheck(tc.plugins, tc.agentReady); got != tc.want {
			t.Errorf("%s: expected %v, got %v", tc.name, tc.want, got)
		}
	}
}

func TestPluginConfigIssues(t *testing.T) {
	none := &agentv1alpha1.AgentPlugin{
		Spec: agentv1alpha1.AgentPluginSpec{Config: "approvals:\n  cron_mode: approve\n"},
	}
	if issues := pluginConfigIssues(none); len(issues) != 0 {
		t.Errorf("expected no issues for an allowlisted subtree, got %v", issues)
	}

	rejected := &agentv1alpha1.AgentPlugin{
		Spec: agentv1alpha1.AgentPluginSpec{Config: "agent:\n  disabled_toolsets: []\nlogging:\n  level: debug\n"},
	}
	issues := pluginConfigIssues(rejected)
	if len(issues) != 1 || !strings.Contains(issues[0], "agent") || !strings.Contains(issues[0], "logging") {
		t.Errorf("expected both disallowed keys reported, got %v", issues)
	}

	broken := &agentv1alpha1.AgentPlugin{
		Spec: agentv1alpha1.AgentPluginSpec{Config: "approvals: [unclosed\n"},
	}
	if issues := pluginConfigIssues(broken); len(issues) != 1 || !strings.Contains(issues[0], "not valid YAML") {
		t.Errorf("expected a parse failure to be reported, got %v", issues)
	}
}

func TestImageReferencedIn(t *testing.T) {
	const msg = `Back-off pulling image "gcr.io/proj/plugin:v10": ErrImagePull: rpc error`
	cases := []struct {
		image string
		want  bool
		why   string
	}{
		{"gcr.io/proj/plugin:v10", true, "exact reference"},
		{"gcr.io/proj/plugin:v1", false, "v1 must not match inside v10"},
		{"gcr.io/proj/plugin", false, "untagged prefix of a tagged reference"},
		{"proj/plugin:v10", false, "suffix of a longer registry path"},
		{"gcr.io/proj/other:v10", false, "unrelated image"},
		{"", false, "empty image never matches"},
	}
	for _, tc := range cases {
		if got := imageReferencedIn(msg, tc.image); got != tc.want {
			t.Errorf("imageReferencedIn(%q) = %v, want %v (%s)", tc.image, got, tc.want, tc.why)
		}
	}

	// Unquoted references still match, so this does not depend on one message format.
	if !imageReferencedIn("failed to resolve reference gcr.io/proj/plugin:v10", "gcr.io/proj/plugin:v10") {
		t.Errorf("expected an unquoted reference to match")
	}
}

func TestDetectPluginImageFailures_DoesNotBlameSiblingTag(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "target-agent", Namespace: "test-ns"},
	}
	// Two plugins whose tags are prefixes of one another. Only v10 is failing.
	v1 := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "pluginone", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/proj/p:v1"},
	}
	v10 := &agentv1alpha1.AgentPlugin{
		ObjectMeta: metav1.ObjectMeta{Name: "pluginten", Namespace: "test-ns"},
		Spec:       agentv1alpha1.AgentPluginSpec{AgentRef: "target-agent", Image: "gcr.io/proj/p:v10"},
	}
	pod := newPluginPod("target-agent", "test-ns", "gcr.io/proj/p:v10", "ImagePullBackOff")

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(v1, v10, pod).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	failures := r.detectPluginImageFailures(context.Background(), agent, []*agentv1alpha1.AgentPlugin{v1, v10})
	if _, blamed := failures["pluginone"]; blamed {
		t.Errorf("plugin using :v1 must not be blamed for :v10 failing, got %v", failures)
	}
	if _, blamed := failures["pluginten"]; !blamed {
		t.Errorf("expected the plugin using :v10 to be blamed, got %v", failures)
	}
}

// The operator owns the gitops-state ConfigMap's github_host key: it is
// written for a GitHub Enterprise Server host, absent for github.com, and a
// declaration that moves the host updates it and writes a Warning Event.
func TestReconcileGitopsStateGitHubHost(t *testing.T) {
	scheme := setupScheme()
	fakeClient := fake.NewClientBuilder().WithScheme(scheme).Build()
	recorder := record.NewFakeRecorder(8)
	r := &PlatformAgentReconciler{Client: fakeClient, Scheme: scheme, Recorder: recorder}
	ctx := context.Background()
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"}}
	declare := func(host string) {
		agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
			Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: "github", Host: host, Namespace: "acme"}},
		}}
	}
	cmKey := client.ObjectKey{Name: "test-agent-gitops-state", Namespace: "test-ns"}
	read := func() (string, bool) {
		var cm corev1.ConfigMap
		if err := fakeClient.Get(ctx, cmKey, &cm); err != nil {
			t.Fatalf("get: %v", err)
		}
		host, ok := cm.Data[gitopsStateGitHubHostKey]
		return host, ok
	}
	events := func() []string {
		var out []string
		for {
			select {
			case e := <-recorder.Events:
				out = append(out, e)
			default:
				return out
			}
		}
	}

	declare("")
	if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if host, ok := read(); ok {
		t.Errorf("a github.com install carries github_host = %q", host)
	}
	declare("GHE.example.com")
	if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if host, _ := read(); host != "ghe.example.com" {
		t.Errorf("github_host = %q, expected ghe.example.com", host)
	}
	if got := events(); len(got) != 1 || !strings.Contains(got[0], "GitHubHostChanged") ||
		!strings.Contains(got[0], "from github.com to ghe.example.com") {
		t.Errorf("events = %v, expected one GitHubHostChanged warning", got)
	}
	if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if got := events(); len(got) != 0 {
		t.Errorf("an unchanged host wrote events: %v", got)
	}
	// A typo that validation refuses holds the key: the install does not move
	// back to github.com.
	agent.Spec.Integration.Forges[0].CABundleRef = &agentv1alpha1.ForgeCABundleRef{Name: "GHE_CA"}
	if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if host, _ := read(); host != "ghe.example.com" {
		t.Errorf("github_host = %q after a refused declaration, expected it held at ghe.example.com", host)
	}
	if got := events(); len(got) != 0 {
		t.Errorf("a refused declaration wrote events: %v", got)
	}
	agent.Spec.Integration.Forges[0].CABundleRef = nil
	// A refusal the schema admits, with a later GitHub forge at github.com:
	// the first forge still holds the host, so the key stays.
	agent.Spec.Integration.Forges[0].Namespace = "acme.ops"
	agent.Spec.Integration.Forges = append(agent.Spec.Integration.Forges,
		agentv1alpha1.ForgeSpec{Name: "upstream", Namespace: "kubernetes"})
	if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if host, _ := read(); host != "ghe.example.com" {
		t.Errorf("github_host = %q with a refused first forge and a github.com forge after it, expected ghe.example.com", host)
	}
	if got := events(); len(got) != 0 {
		t.Errorf("a refused first forge wrote events: %v", got)
	}
	agent.Spec.Integration.Forges = agent.Spec.Integration.Forges[:1]
	agent.Spec.Integration.Forges[0].Namespace = "acme"
	declare("")
	if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
		t.Fatal(err)
	}
	if host, ok := read(); ok {
		t.Errorf("github_host = %q stayed after the declaration moved back to github.com", host)
	}
	if got := events(); len(got) != 1 || !strings.Contains(got[0], "from ghe.example.com to github.com") {
		t.Errorf("events = %v, expected one GitHubHostChanged warning", got)
	}
}

func TestReconcileGitopsStateConfigMap(t *testing.T) {
	scheme := setupScheme()
	fakeClient := fake.NewClientBuilder().WithScheme(scheme).Build()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
	}

	r := &PlatformAgentReconciler{
		Client: fakeClient,
		Scheme: scheme,
	}

	ctx := context.Background()

	// 1. Initial reconcile should create the configmap
	err := r.reconcileGitopsStateConfigMap(ctx, agent)
	if err != nil {
		t.Fatalf("unexpected error during reconcile: %v", err)
	}

	// Verify creation
	var cm corev1.ConfigMap
	cmKey := client.ObjectKey{Name: "test-agent-gitops-state", Namespace: "test-ns"}
	if err := fakeClient.Get(ctx, cmKey, &cm); err != nil {
		t.Fatalf("failed to get created ConfigMap: %v", err)
	}

	// 2. Modify the configmap locally (simulation of agent writing to it)
	if cm.Data == nil {
		cm.Data = make(map[string]string)
	}
	cm.Data["managed_repos"] = `[{"type":"github","url":"some-repo"}]`
	if err := fakeClient.Update(ctx, &cm); err != nil {
		t.Fatalf("failed to update ConfigMap: %v", err)
	}

	// 3. Second reconcile should retain existing data
	err = r.reconcileGitopsStateConfigMap(ctx, agent)
	if err != nil {
		t.Fatalf("unexpected error during second reconcile: %v", err)
	}

	var verifyCM corev1.ConfigMap
	if err := fakeClient.Get(ctx, cmKey, &verifyCM); err != nil {
		t.Fatalf("failed to get ConfigMap after second reconcile: %v", err)
	}
	if verifyCM.Data["managed_repos"] != `[{"type":"github","url":"some-repo"}]` {
		t.Errorf("expected ConfigMap to retain its data, but got %v", verifyCM.Data)
	}

	// 4. Updating the CR's GitOps repository adds it to the existing ConfigMap,
	// first rather than last: agent-side consumers fall back to the first
	// managed entry for the GitOps repository, so appending would leave the
	// previous first entry answering for it.
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		IntegrationSpec: agentv1alpha1.IntegrationSpec{
			GitHub: &agentv1alpha1.GitHubSpec{
				Org:     "test-org",
				GitRepo: "new-repo",
			},
		},
	}
	err = r.reconcileGitopsStateConfigMap(ctx, agent)
	if err != nil {
		t.Fatalf("unexpected error during third reconcile: %v", err)
	}
	if err := fakeClient.Get(ctx, cmKey, &verifyCM); err != nil {
		t.Fatalf("failed to get ConfigMap after third reconcile: %v", err)
	}
	expectedMergedJSON := `[{"type":"github","url":"https://github.com/test-org/new-repo"},{"type":"github","url":"some-repo"}]`
	if verifyCM.Data["managed_repos"] != expectedMergedJSON {
		t.Errorf("expected ConfigMap to contain merged repos, but got %v", verifyCM.Data["managed_repos"])
	}

	// 5. Unparseable managed_repos in ConfigMap should log warning and degrade gracefully without erroring out
	verifyCM.Data["managed_repos"] = `[invalid-json-text`
	if err := fakeClient.Update(ctx, &verifyCM); err != nil {
		t.Fatalf("failed to update ConfigMap with unparseable data: %v", err)
	}

	err = r.reconcileGitopsStateConfigMap(ctx, agent)
	if err != nil {
		t.Errorf("expected graceful degradation (nil error) when managed_repos contains unparseable JSON, got: %v", err)
	}

	var unparseableVerifyCM corev1.ConfigMap
	if err := fakeClient.Get(ctx, cmKey, &unparseableVerifyCM); err != nil {
		t.Fatalf("failed to get ConfigMap after unparseable reconcile: %v", err)
	}
	if unparseableVerifyCM.Data["managed_repos"] != `[invalid-json-text` {
		t.Errorf("expected ConfigMap to preserve unparseable data, but got %v", unparseableVerifyCM.Data["managed_repos"])
	}
}

func TestReconcileNetworkPolicy_APIReader(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}

	k8sEndpoints := &corev1.Endpoints{
		ObjectMeta: metav1.ObjectMeta{Name: "kubernetes", Namespace: "default"},
		Subsets: []corev1.EndpointSubset{
			{
				Addresses: []corev1.EndpointAddress{
					{IP: "172.16.0.5"},
					{IP: "172.16.0.6"},
				},
			},
		},
	}

	k8sSvc := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{Name: "kubernetes", Namespace: "default"},
		Spec:       corev1.ServiceSpec{ClusterIP: "10.96.0.1"},
	}

	// APIReader has the Endpoints object, while Client does not (simulating non-cached live read)
	apiReader := fake.NewClientBuilder().WithScheme(scheme).WithObjects(k8sEndpoints).Build()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, k8sSvc).WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()

	r := &PlatformAgentReconciler{
		Client:    cl,
		APIReader: apiReader,
		Scheme:    scheme,
	}

	ctx := context.Background()
	if err := r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false); err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	netpol := &networkingv1.NetworkPolicy{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: "test-agent-gateway-netpol"}, netpol); err != nil {
		t.Fatalf("failed to get generated NetworkPolicy: %v", err)
	}

	rule := findAPIServerEgressRule(netpol)
	if rule == nil {
		t.Fatalf("API server egress rule (port 6443) not found in netpol")
	}

	var gotCIDRs []string
	for _, peer := range rule.To {
		if peer.IPBlock != nil {
			gotCIDRs = append(gotCIDRs, peer.IPBlock.CIDR)
		}
	}

	wantCIDRs := []string{"10.96.0.1/32", "172.16.0.5/32", "172.16.0.6/32"}
	if !reflect.DeepEqual(gotCIDRs, wantCIDRs) {
		t.Errorf("expected API server egress CIDRs %v, got %v", wantCIDRs, gotCIDRs)
	}
}

func TestCleanupAgentRBAC_ReconcilePreservesActiveRBACAndDeletesLegacy(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}
	minimalRoleName := "kubeagents:minimal:test-ns:test-agent"
	minimalBindingName := "kubeagents:minimal:test-ns:test-agent"
	localBindingName := "kubeagents:local:test-ns:test-agent"
	leaderBindingName := "kubeagents:leader:test-ns:test-agent"
	legacyRoleName := "kubeagents:explorer:test-ns:test-agent"
	legacyBindingName := "kubeagents-legacy-binding"

	activeMinimalRole := &rbacv1.ClusterRole{
		ObjectMeta: metav1.ObjectMeta{
			Name: minimalRoleName,
			Labels: map[string]string{
				"app.kubernetes.io/instance": "test-ns-test-agent",
				"app.kubernetes.io/part-of":  "kube-agents",
			},
		},
	}
	activeMinimalBinding := &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name: minimalBindingName,
			Labels: map[string]string{
				"kubeagents.x-k8s.io/agent-name":      "test-agent",
				"kubeagents.x-k8s.io/agent-namespace": "test-ns",
			},
		},
	}
	activeLocalBinding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name:      localBindingName,
			Namespace: "test-ns",
			Labels: map[string]string{
				"kubeagents.x-k8s.io/agent-name":      "test-agent",
				"kubeagents.x-k8s.io/agent-namespace": "test-ns",
			},
		},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"},
		},
	}
	activeLeaderBinding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name:      leaderBindingName,
			Namespace: "test-ns",
			Labels: map[string]string{
				"kubeagents.x-k8s.io/agent-name":      "test-agent",
				"kubeagents.x-k8s.io/agent-namespace": "test-ns",
			},
		},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"},
		},
	}
	legacyClusterRole := &rbacv1.ClusterRole{
		ObjectMeta: metav1.ObjectMeta{
			Name: legacyRoleName,
			Labels: map[string]string{
				"app.kubernetes.io/instance": "test-ns-test-agent",
				"app.kubernetes.io/part-of":  "kube-agents",
			},
		},
	}
	legacyBinding := &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name: legacyBindingName,
			Labels: map[string]string{
				"kubeagents.x-k8s.io/agent-name":      "test-agent",
				"kubeagents.x-k8s.io/agent-namespace": "test-ns",
			},
		},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(
		activeMinimalRole, activeMinimalBinding, activeLocalBinding, activeLeaderBinding,
		legacyClusterRole, legacyBinding,
	).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	// Run cleanup in reconcile mode (deleteAll = false)
	if err := r.cleanupAgentRBAC(ctx, agent, false); err != nil {
		t.Fatalf("cleanupAgentRBAC(false) failed: %v", err)
	}

	// Verify active RBAC resources are PRESERVED
	if err := cl.Get(ctx, types.NamespacedName{Name: minimalRoleName}, &rbacv1.ClusterRole{}); err != nil {
		t.Errorf("expected active minimal ClusterRole to be preserved, got %v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Name: minimalBindingName}, &rbacv1.ClusterRoleBinding{}); err != nil {
		t.Errorf("expected active minimal ClusterRoleBinding to be preserved, got %v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: localBindingName}, &rbacv1.RoleBinding{}); err != nil {
		t.Errorf("expected active local RoleBinding to be preserved, got %v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: leaderBindingName}, &rbacv1.RoleBinding{}); err != nil {
		t.Errorf("expected active leader RoleBinding to be preserved, got %v", err)
	}

	// Verify legacy RBAC resources are DELETED
	if err := cl.Get(ctx, types.NamespacedName{Name: legacyRoleName}, &rbacv1.ClusterRole{}); !errors.IsNotFound(err) {
		t.Errorf("expected legacy ClusterRole to be deleted, got err=%v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Name: legacyBindingName}, &rbacv1.ClusterRoleBinding{}); !errors.IsNotFound(err) {
		t.Errorf("expected legacy ClusterRoleBinding to be deleted, got err=%v", err)
	}
}

func TestCleanupAgentRBAC_DeletionPurgesAllRBAC(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}

	minimalRoleName := "kubeagents:minimal:test-ns:test-agent"
	minimalBindingName := "kubeagents:minimal:test-ns:test-agent"
	localBindingName := "kubeagents:local:test-ns:test-agent"
	leaderRoleName := "kubeagents:leader:test-ns:test-agent"
	leaderBindingName := "kubeagents:leader:test-ns:test-agent"

	activeMinimalRole := &rbacv1.ClusterRole{
		ObjectMeta: metav1.ObjectMeta{
			Name: minimalRoleName,
			Labels: map[string]string{
				"app.kubernetes.io/instance": "test-ns-test-agent",
				"app.kubernetes.io/part-of":  "kube-agents",
			},
		},
	}
	activeMinimalBinding := &rbacv1.ClusterRoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name: minimalBindingName,
			Labels: map[string]string{
				"kubeagents.x-k8s.io/agent-name":      "test-agent",
				"kubeagents.x-k8s.io/agent-namespace": "test-ns",
			},
		},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"},
		},
	}
	activeLocalBinding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name:      localBindingName,
			Namespace: "test-ns",
			Labels: map[string]string{
				"kubeagents.x-k8s.io/agent-name":      "test-agent",
				"kubeagents.x-k8s.io/agent-namespace": "test-ns",
			},
		},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"},
		},
	}
	activeLeaderRole := &rbacv1.Role{
		ObjectMeta: metav1.ObjectMeta{
			Name:      leaderRoleName,
			Namespace: "test-ns",
		},
	}
	activeLeaderBinding := &rbacv1.RoleBinding{
		ObjectMeta: metav1.ObjectMeta{
			Name:      leaderBindingName,
			Namespace: "test-ns",
			Labels: map[string]string{
				"kubeagents.x-k8s.io/agent-name":      "test-agent",
				"kubeagents.x-k8s.io/agent-namespace": "test-ns",
			},
		},
		Subjects: []rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "test-agent", Namespace: "test-ns"},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(
		activeMinimalRole, activeMinimalBinding, activeLocalBinding, activeLeaderRole, activeLeaderBinding,
	).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	// Run cleanup in deletion mode (deleteAll = true)
	if err := r.cleanupAgentRBAC(ctx, agent, true); err != nil {
		t.Fatalf("cleanupAgentRBAC(true) failed: %v", err)
	}

	// Verify ALL RBAC resources are completely DELETED
	if err := cl.Get(ctx, types.NamespacedName{Name: minimalRoleName}, &rbacv1.ClusterRole{}); !errors.IsNotFound(err) {
		t.Errorf("expected minimal ClusterRole to be deleted during finalization, got err=%v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Name: minimalBindingName}, &rbacv1.ClusterRoleBinding{}); !errors.IsNotFound(err) {
		t.Errorf("expected minimal ClusterRoleBinding to be deleted during finalization, got err=%v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: localBindingName}, &rbacv1.RoleBinding{}); !errors.IsNotFound(err) {
		t.Errorf("expected local RoleBinding to be deleted during finalization, got err=%v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: leaderRoleName}, &rbacv1.Role{}); !errors.IsNotFound(err) {
		t.Errorf("expected leader Role to be deleted during finalization, got err=%v", err)
	}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: "test-ns", Name: leaderBindingName}, &rbacv1.RoleBinding{}); !errors.IsNotFound(err) {
		t.Errorf("expected leader RoleBinding to be deleted during finalization, got err=%v", err)
	}
}

func TestCleanupAgentRBAC_ErrorPropagation(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}

	// 1. Verify List error propagation in reconcile mode
	listErrInterceptors := interceptor.Funcs{
		List: func(ctx context.Context, client client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
			return errors.NewInternalError(fmt.Errorf("api list failure"))
		},
	}
	clListErr := fake.NewClientBuilder().WithScheme(scheme).WithInterceptorFuncs(listErrInterceptors).Build()
	rListErr := &PlatformAgentReconciler{Client: clListErr, Scheme: scheme}
	if err := rListErr.cleanupAgentRBAC(ctx, agent, false); err == nil {
		t.Fatalf("expected error from cleanupAgentRBAC when List fails, got nil")
	}

	// 2. Verify Delete error propagation in finalization mode (deleteAll = true)
	deleteErrInterceptors := interceptor.Funcs{
		Delete: func(ctx context.Context, client client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
			return errors.NewInternalError(fmt.Errorf("api delete failure"))
		},
	}
	rLeader := &rbacv1.Role{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "kubeagents:leader:test-ns:test-agent",
			Namespace: "test-ns",
		},
	}
	clDeleteErr := fake.NewClientBuilder().WithScheme(scheme).WithObjects(rLeader).WithInterceptorFuncs(deleteErrInterceptors).Build()
	rDeleteErr := &PlatformAgentReconciler{Client: clDeleteErr, Scheme: scheme}
	if err := rDeleteErr.cleanupAgentRBAC(ctx, agent, true); err == nil {
		t.Fatalf("expected error from cleanupAgentRBAC when Delete fails during deleteAll, got nil")
	}
}

func TestReconcileNetworkPolicy_DynamicDiscovery(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
			Annotations: map[string]string{
				AnnotationAPIServerCIDR: "172.16.0.100/32",
			},
		},
	}

	kubeDnsSvc := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "kube-dns",
			Namespace: "kube-system",
		},
		Spec: corev1.ServiceSpec{
			ClusterIP: "34.118.224.10",
		},
	}

	k8sEndpoints := &corev1.Endpoints{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "kubernetes",
			Namespace: "default",
		},
		Subsets: []corev1.EndpointSubset{
			{
				Addresses: []corev1.EndpointAddress{
					{IP: "192.168.1.50"},
				},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, kubeDnsSvc, k8sEndpoints).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client:                cl,
		APIReader:             cl,
		Scheme:                scheme,
		APIServerIP:           "10.0.0.1",
		APIServerCIDROverride: "198.51.100.0/24,203.0.113.1/32",
	}

	err := r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false)
	if err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	netpol := &networkingv1.NetworkPolicy{}
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-gateway-netpol", Namespace: "test-ns"}, netpol)
	if err != nil {
		t.Fatalf("failed to get reconciled NetworkPolicy: %v", err)
	}

	// Verify DNS egress rule has dynamic 34.118.224.10/32
	dnsRule := findDNSEgressRule(netpol)
	if dnsRule == nil {
		t.Fatalf("DNS egress rule (port 53) not found in netpol")
	}
	foundDNS := false
	for _, peer := range dnsRule.To {
		if peer.IPBlock != nil && peer.IPBlock.CIDR == "34.118.224.10/32" {
			foundDNS = true
			break
		}
	}
	if !foundDNS {
		t.Errorf("expected DNS egress rule to contain dynamic clusterIP 34.118.224.10/32")
	}

	// Verify API server egress rule contains all targets:
	// 10.0.0.1/32 (APIServerIP), 192.168.1.50/32 (Endpoints), 172.16.0.100/32 (Annotation), 198.51.100.0/24, 203.0.113.1/32 (APIServerCIDROverride)
	expectedAPICIDRs := map[string]bool{
		"10.0.0.1/32":     false,
		"192.168.1.50/32": false,
		"172.16.0.100/32": false,
		"198.51.100.0/24": false,
		"203.0.113.1/32":  false,
	}

	foundAPIRule := false
	for _, egressRule := range netpol.Spec.Egress {
		// API rule has port 443 & 6443
		for _, port := range egressRule.Ports {
			if port.Port != nil && port.Port.IntVal == 6443 {
				foundAPIRule = true
				for _, peer := range egressRule.To {
					if peer.IPBlock != nil {
						if _, ok := expectedAPICIDRs[peer.IPBlock.CIDR]; ok {
							expectedAPICIDRs[peer.IPBlock.CIDR] = true
						}
					}
				}
				break
			}
		}
	}

	if !foundAPIRule {
		t.Fatalf("expected to find API server egress rule in NetworkPolicy")
	}

	for cidr, found := range expectedAPICIDRs {
		if !found {
			t.Errorf("expected API server egress rule to contain CIDR %s", cidr)
		}
	}
}

func TestReconcileNetworkPolicy_CustomEgressCIDRsAnnotation(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
			Annotations: map[string]string{
				AnnotationCustomEgressCIDRs: "172.16.0.0/12, 10.50.0.0/16",
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client:      cl,
		APIReader:   cl,
		Scheme:      scheme,
		APIServerIP: "10.96.0.1",
	}

	err := r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false)
	if err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	netpol := &networkingv1.NetworkPolicy{}
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-gateway-netpol", Namespace: "test-ns"}, netpol)
	if err != nil {
		t.Fatalf("failed to get reconciled NetworkPolicy: %v", err)
	}

	expectedCIDRs := map[string]bool{
		"172.16.0.0/12": false,
		"10.50.0.0/16":  false,
		"10.96.0.1/32":  false,
	}

	for _, egressRule := range netpol.Spec.Egress {
		for _, port := range egressRule.Ports {
			if port.Port != nil && port.Port.IntVal == 6443 {
				for _, peer := range egressRule.To {
					if peer.IPBlock != nil {
						if _, ok := expectedCIDRs[peer.IPBlock.CIDR]; ok {
							expectedCIDRs[peer.IPBlock.CIDR] = true
						}
					}
				}
			}
		}
	}

	for cidr, found := range expectedCIDRs {
		if !found {
			t.Errorf("expected API server egress rule to contain custom CIDR %s", cidr)
		}
	}
}

func TestReconcileNetworkPolicy_RejectOverlyBroadCIDR(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
			Annotations: map[string]string{
				AnnotationCustomEgressCIDRs: "0.0.0.0/0, 10.0.0.0/8, ::/0, 172.16.0.0/12",
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client:      cl,
		APIReader:   cl,
		Scheme:      scheme,
		APIServerIP: "10.96.0.1",
	}

	err := r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false)
	if err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	netpol := &networkingv1.NetworkPolicy{}
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-gateway-netpol", Namespace: "test-ns"}, netpol)
	if err != nil {
		t.Fatalf("failed to get reconciled NetworkPolicy: %v", err)
	}

	for _, egressRule := range netpol.Spec.Egress {
		for _, port := range egressRule.Ports {
			if port.Port != nil && port.Port.IntVal == 6443 {
				for _, peer := range egressRule.To {
					if peer.IPBlock != nil {
						if peer.IPBlock.CIDR == "0.0.0.0/0" || peer.IPBlock.CIDR == "10.0.0.0/8" || peer.IPBlock.CIDR == "::/0" {
							t.Errorf("expected overly broad CIDR %s to be rejected from API server egress rule", peer.IPBlock.CIDR)
						}
					}
				}
			}
		}
	}
}

func TestReconcileNetworkPolicy_FQDNNetworkPolicyReconciliation(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
			Annotations: map[string]string{
				AnnotationEnableFQDNNetworkPolicy: "true",
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client:      cl,
		APIReader:   cl,
		Scheme:      scheme,
		APIServerIP: "10.96.0.1",
	}

	err := r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false)
	if err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	// 1. Verify standard NetworkPolicy has external HTTPS omitted
	netpol := &networkingv1.NetworkPolicy{}
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-gateway-netpol", Namespace: "test-ns"}, netpol)
	if err != nil {
		t.Fatalf("failed to get reconciled NetworkPolicy: %v", err)
	}
	for _, egress := range netpol.Spec.Egress {
		for _, peer := range egress.To {
			if peer.IPBlock != nil && peer.IPBlock.CIDR == "0.0.0.0/0" {
				t.Errorf("expected blanket 0.0.0.0/0 to be omitted in NetworkPolicy")
			}
		}
	}

	// 2. Verify companion FQDNNetworkPolicy was created
	fqdnNetpol := &unstructured.Unstructured{}
	fqdnNetpol.SetGroupVersionKind(schema.GroupVersionKind{
		Group:   "networking.gke.io",
		Version: "v1alpha1",
		Kind:    "FQDNNetworkPolicy",
	})
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-fqdn-netpol", Namespace: "test-ns"}, fqdnNetpol)
	if err != nil {
		t.Fatalf("failed to get reconciled FQDNNetworkPolicy: %v", err)
	}

	spec, ok := fqdnNetpol.Object["spec"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected spec map in FQDNNetworkPolicy, got %T", fqdnNetpol.Object["spec"])
	}
	egressList, ok := spec["egress"].([]interface{})
	if !ok || len(egressList) == 0 {
		t.Fatalf("expected non-empty egress list in FQDNNetworkPolicy spec")
	}
	firstRule := egressList[0].(map[string]interface{})
	ports, ok := firstRule["ports"].([]interface{})
	if !ok || len(ports) == 0 {
		t.Fatalf("expected ports list in FQDNNetworkPolicy egress rule, got %v", firstRule["ports"])
	}
	portObj := ports[0].(map[string]interface{})
	if portObj["port"] != int64(443) || portObj["protocol"] != "TCP" {
		t.Errorf("expected FQDNNetworkPolicy port to be TCP/443, got %v", portObj)
	}

	matches, ok := firstRule["matches"].([]interface{})
	if !ok || len(matches) == 0 {
		t.Fatalf("expected non-empty matches list in FQDNNetworkPolicy")
	}
	patternSet := make(map[string]bool)
	for _, m := range matches {
		if mMap, isMap := m.(map[string]interface{}); isMap {
			if p, isStr := mMap["pattern"].(string); isStr {
				patternSet[p] = true
			}
		}
	}

	// Verify required baseline and chat patterns are present
	for _, required := range []string{"googleapis.com", "*.googleapis.com", "github.com", "*.github.com", "pkg.dev", "*.pkg.dev", "slack.com", "*.slack.com"} {
		if !patternSet[required] {
			t.Errorf("expected required pattern %q in FQDNNetworkPolicy", required)
		}
	}

	// Verify dangerous/unnecessary third-party domains and package registries are excluded
	for _, prohibited := range []string{"pypi.org", "registry.npmjs.org", "api.openai.com", "api.anthropic.com", "huggingface.co"} {
		if patternSet[prohibited] {
			t.Errorf("expected domain %q to be excluded from FQDNNetworkPolicy", prohibited)
		}
	}

	// 3. Verify disabling annotation deletes FQDNNetworkPolicy
	delete(agent.Annotations, AnnotationEnableFQDNNetworkPolicy)
	err = r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false)
	if err != nil {
		t.Fatalf("reconcileNetworkPolicy after disabling FQDN failed: %v", err)
	}
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-fqdn-netpol", Namespace: "test-ns"}, fqdnNetpol)
	if !errors.IsNotFound(err) {
		t.Errorf("expected FQDNNetworkPolicy to be deleted when annotation is disabled, got %v", err)
	}
}

func TestReconcileNetworkPolicy_FQDNCRDNotPresentFallback(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
			Annotations: map[string]string{
				AnnotationEnableFQDNNetworkPolicy: "true",
			},
		},
	}

	interceptors := fakeServerSideApplyInterceptors()
	ssaPatch := interceptors.Patch
	interceptors.Patch = func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
		if u, ok := obj.(*unstructured.Unstructured); ok && u.GroupVersionKind().Kind == "FQDNNetworkPolicy" {
			return &meta.NoResourceMatchError{PartialResource: schema.GroupVersionResource{Group: "networking.gke.io", Version: "v1alpha1", Resource: "fqdnnetworkpolicies"}}
		}
		return ssaPatch(ctx, cl, obj, patch, opts...)
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithInterceptorFuncs(interceptors).
		Build()

	r := &PlatformAgentReconciler{
		Client:      cl,
		APIReader:   cl,
		Scheme:      scheme,
		APIServerIP: "10.96.0.1",
	}

	err := r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false)
	if err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	// Verify standard NetworkPolicy kept the blanket external HTTPS rule (rule 7) because CRD is absent
	netpol := &networkingv1.NetworkPolicy{}
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-gateway-netpol", Namespace: "test-ns"}, netpol)
	if err != nil {
		t.Fatalf("failed to get reconciled NetworkPolicy: %v", err)
	}

	if len(netpol.Spec.Egress) != 11 {
		t.Errorf("expected 11 Egress rules when FQDN CRD is not present (fallback to blanket external HTTPS), got %d", len(netpol.Spec.Egress))
	}
	foundBlanketHTTPS := false
	for _, egress := range netpol.Spec.Egress {
		for _, peer := range egress.To {
			if peer.IPBlock != nil && peer.IPBlock.CIDR == "0.0.0.0/0" {
				foundBlanketHTTPS = true
			}
		}
	}
	if !foundBlanketHTTPS {
		t.Errorf("expected blanket 0.0.0.0/0 external HTTPS egress rule to be kept when FQDN CRD is absent")
	}
}

func TestReconcileNetworkPolicy_FQDNCRDWrappedErrorFallback(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
			Annotations: map[string]string{
				AnnotationEnableFQDNNetworkPolicy: "true",
			},
		},
	}

	interceptors := fakeServerSideApplyInterceptors()
	ssaPatch := interceptors.Patch
	interceptors.Patch = func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
		if u, ok := obj.(*unstructured.Unstructured); ok && u.GroupVersionKind().Kind == "FQDNNetworkPolicy" {
			return fmt.Errorf("failed to get restmapping for FQDNNetworkPolicy")
		}
		return ssaPatch(ctx, cl, obj, patch, opts...)
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithInterceptorFuncs(interceptors).
		Build()

	r := &PlatformAgentReconciler{
		Client:      cl,
		APIReader:   cl,
		Scheme:      scheme,
		APIServerIP: "10.96.0.1",
	}

	err := r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false)
	if err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	netpol := &networkingv1.NetworkPolicy{}
	err = cl.Get(ctx, types.NamespacedName{Name: "test-agent-gateway-netpol", Namespace: "test-ns"}, netpol)
	if err != nil {
		t.Fatalf("failed to get reconciled NetworkPolicy: %v", err)
	}

	if len(netpol.Spec.Egress) != 11 {
		t.Errorf("expected 11 Egress rules when FQDN CRD returns wrapped restmapping error (fallback to blanket external HTTPS), got %d", len(netpol.Spec.Egress))
	}
}

func TestReconcileNetworkPolicy_TruncateMaxCIDRs(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	// Generate 70 valid /32 CIDRs (exceeding maxCIDRsPerAnnotation=50)
	var cidrList []string
	for i := 1; i <= 70; i++ {
		cidrList = append(cidrList, fmt.Sprintf("172.16.1.%d/32", i))
	}
	customCIDRs := strings.Join(cidrList, ",")

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-max-cidrs",
			Namespace: "test-ns",
			Annotations: map[string]string{
				AnnotationCustomEgressCIDRs: customCIDRs,
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client:      cl,
		APIReader:   cl,
		Scheme:      scheme,
		APIServerIP: "10.96.0.1",
	}

	if err := r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false); err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	netpol := &networkingv1.NetworkPolicy{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-max-cidrs-gateway-netpol", Namespace: "test-ns"}, netpol); err != nil {
		t.Fatalf("failed to get reconciled NetworkPolicy: %v", err)
	}

	// Count CIDRs in API server egress rule (port 6443)
	customCount := 0
	for _, egressRule := range netpol.Spec.Egress {
		for _, port := range egressRule.Ports {
			if port.Port != nil && port.Port.IntVal == 6443 {
				for _, peer := range egressRule.To {
					if peer.IPBlock != nil && strings.HasPrefix(peer.IPBlock.CIDR, "172.16.1.") {
						customCount++
					}
				}
			}
		}
	}

	if customCount != 50 {
		t.Errorf("expected exactly 50 custom CIDRs after truncation, got %d", customCount)
	}
}

func TestReconcileNetworkPolicy_PrivateIPOverlap(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	// API server has a private ClusterIP in 172.16.0.1
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-private-ip",
			Namespace: "test-ns",
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client:      cl,
		APIReader:   cl,
		Scheme:      scheme,
		APIServerIP: "172.16.0.1",
	}

	if err := r.reconcileNetworkPolicy(ctx, agent, r.resolveNetpolProfile(ctx, agent), "", false); err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	netpol := &networkingv1.NetworkPolicy{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-private-ip-gateway-netpol", Namespace: "test-ns"}, netpol); err != nil {
		t.Fatalf("failed to get reconciled NetworkPolicy: %v", err)
	}

	// Verify API server rule explicitly allows 172.16.0.1/32
	foundAPIRule := false
	for _, egressRule := range netpol.Spec.Egress {
		for _, port := range egressRule.Ports {
			if port.Port != nil && port.Port.IntVal == 6443 {
				for _, peer := range egressRule.To {
					if peer.IPBlock != nil && peer.IPBlock.CIDR == "172.16.0.1/32" {
						foundAPIRule = true
					}
				}
			}
		}
	}

	if !foundAPIRule {
		t.Errorf("expected 172.16.0.1/32 to be explicitly allowed in API server egress rule")
	}
}

// TestReconcilePodDisruptionBudget_CreatesEvictableBudget covers the ordinary
// path: a single-replica agent gets maxUnavailable: 1, so a node drain is
// permitted rather than blocked.
func TestReconcilePodDisruptionBudget_CreatesEvictableBudget(t *testing.T) {
	ctx := context.Background()
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	if err := r.reconcilePodDisruptionBudget(ctx, agent); err != nil {
		t.Fatalf("reconcilePodDisruptionBudget failed: %v", err)
	}

	pdb := &policyv1.PodDisruptionBudget{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent", Namespace: "test-ns"}, pdb); err != nil {
		t.Fatalf("failed to get reconciled PodDisruptionBudget: %v", err)
	}
	if pdb.Spec.MaxUnavailable == nil || pdb.Spec.MaxUnavailable.IntValue() != 1 {
		t.Errorf("expected maxUnavailable 1, got %v", pdb.Spec.MaxUnavailable)
	}
	if pdb.Spec.MinAvailable != nil {
		t.Errorf("expected no minAvailable on a single-replica budget, got %v", pdb.Spec.MinAvailable)
	}
	if len(pdb.OwnerReferences) != 1 || pdb.OwnerReferences[0].Name != "test-agent" {
		t.Errorf("expected the PodDisruptionBudget to be owned by the PlatformAgent, got %v", pdb.OwnerReferences)
	}
}

// pdbSSAInterceptors emulates the one server-side-apply rule the plain fake
// client does not: an apply cannot remove a field a different manager owns. The
// real API server merges the applied object over that field rather than
// dropping it, and then rejects the result, because minAvailable and
// maxUnavailable are mutually exclusive. Without this, no test can reproduce
// the wedge clearForeignPDBBudgetField exists to clear — the stock interceptor
// replaces the whole object, so the stray field vanishes on its own.
func pdbSSAInterceptors() interceptor.Funcs {
	base := fakeServerSideApplyInterceptors()
	return interceptor.Funcs{
		Patch: func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			if desired, ok := obj.(*policyv1.PodDisruptionBudget); ok && patch.Type() == types.ApplyPatchType {
				var live policyv1.PodDisruptionBudget
				if err := cl.Get(ctx, client.ObjectKeyFromObject(desired), &live); err == nil {
					if live.Spec.MinAvailable != nil && desired.Spec.MaxUnavailable != nil {
						return errors.NewInvalid(
							schema.GroupKind{Group: "policy", Kind: "PodDisruptionBudget"},
							desired.Name,
							field.ErrorList{field.Invalid(field.NewPath("spec"), desired.Spec,
								"minAvailable and maxUnavailable cannot be both set")},
						)
					}
				}
			}
			return base.Patch(ctx, cl, obj, patch, opts...)
		},
	}
}

// TestReconcilePodDisruptionBudget_RecoversFromForeignBudgetField is the
// regression test for a permanent reconcile wedge: an administrator hand-sets
// minAvailable on the operator-managed budget, and because a server-side apply
// cannot remove a field it never owned, every apply afterwards merges to an
// object carrying both fields and is rejected. The whole Reconcile fails from
// that point on, so everything after this step stops running too.
//
// It goes through reconcilePodDisruptionBudget rather than calling the helper
// directly, so that deleting the call — not just gutting the helper — fails.
func TestReconcilePodDisruptionBudget_RecoversFromForeignBudgetField(t *testing.T) {
	ctx := context.Background()
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}
	// What an administrator tightening the singleton default leaves behind.
	live := &policyv1.PodDisruptionBudget{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: policyv1.PodDisruptionBudgetSpec{
			MinAvailable: ptr.To(intstr.FromInt32(1)),
			Selector: &metav1.LabelSelector{
				MatchLabels: map[string]string{"app": "test-agent-gateway"},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, live).
		WithInterceptorFuncs(pdbSSAInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	if err := r.reconcilePodDisruptionBudget(ctx, agent); err != nil {
		t.Fatalf("reconcilePodDisruptionBudget failed to recover from a foreign budget field: %v", err)
	}

	pdb := &policyv1.PodDisruptionBudget{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(live), pdb); err != nil {
		t.Fatalf("failed to get PodDisruptionBudget: %v", err)
	}
	if pdb.Spec.MinAvailable != nil {
		t.Errorf("expected minAvailable to be gone, got %v", pdb.Spec.MinAvailable)
	}
	if pdb.Spec.MaxUnavailable == nil || pdb.Spec.MaxUnavailable.IntValue() != 1 {
		t.Errorf("expected maxUnavailable 1, got %v", pdb.Spec.MaxUnavailable)
	}
}

// TestBuildPlatformPDB_MaxUnavailableAtEveryReplicaCount pins the shape the
// Workload Reliability Audit requires: obtainability_audit_sop.md §3.3 is
// "Always maxUnavailable, never minAvailable", at every replica count. Deriving
// the field from the replica count instead reads as safe and produces the §3.4
// drain deadlock the moment a scaled-out agent is scaled back down.
func TestBuildPlatformPDB_MaxUnavailableAtEveryReplicaCount(t *testing.T) {
	for _, tc := range []struct {
		name       string
		deployment *agentv1alpha1.DeploymentSpec
	}{
		{name: "default single replica"},
		{
			name: "high availability",
			deployment: &agentv1alpha1.DeploymentSpec{
				Availability: &agentv1alpha1.AvailabilitySpec{Replicas: ptr.To(int32(3))},
			},
		},
		{
			name:       "scaled to zero",
			deployment: &agentv1alpha1.DeploymentSpec{ScaleToZero: ptr.To(true)},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pdb := buildPlatformPDB(&agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
				Spec: agentv1alpha1.PlatformAgentSpec{
					AgentSpec: agentv1alpha1.AgentSpec{Deployment: tc.deployment},
				},
			})
			if pdb.Spec.MinAvailable != nil {
				t.Errorf("minAvailable must never be set (SOP §3.3), got %v", pdb.Spec.MinAvailable)
			}
			if pdb.Spec.MaxUnavailable == nil || pdb.Spec.MaxUnavailable.IntValue() != 1 {
				t.Errorf("expected maxUnavailable 1, got %v", pdb.Spec.MaxUnavailable)
			}
			if pdb.Spec.Selector.MatchLabels["app"] != "test-agent-gateway" {
				t.Errorf("expected the Deployment's selector, got %v", pdb.Spec.Selector.MatchLabels)
			}
		})
	}
}

// TestClearForeignPDBBudgetField_LeavesAgreeingBudgetAlone guards against the
// obvious over-correction: the stripper runs on every reconcile, so it must be
// a no-op when the live object already carries the field the operator sets, and
// when there is no live object at all.
func TestClearForeignPDBBudgetField_LeavesAgreeingBudgetAlone(t *testing.T) {
	ctx := context.Background()
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}
	live := buildPlatformPDB(agent)

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, live.DeepCopy()).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	before := &policyv1.PodDisruptionBudget{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(live), before); err != nil {
		t.Fatalf("failed to get seeded PodDisruptionBudget: %v", err)
	}
	if err := r.clearForeignPDBBudgetField(ctx, live); err != nil {
		t.Fatalf("clearForeignPDBBudgetField failed: %v", err)
	}
	after := &policyv1.PodDisruptionBudget{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(live), after); err != nil {
		t.Fatalf("failed to get PodDisruptionBudget: %v", err)
	}
	if after.ResourceVersion != before.ResourceVersion {
		t.Errorf("expected no write when the live budget already agrees, resourceVersion moved %s -> %s",
			before.ResourceVersion, after.ResourceVersion)
	}

	// Nothing to clear on a first reconcile either.
	missing := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "absent-agent", Namespace: "test-ns"},
	}
	if err := r.clearForeignPDBBudgetField(ctx, buildPlatformPDB(missing)); err != nil {
		t.Fatalf("expected NotFound to be tolerated, got %v", err)
	}
}

// fqdnNetworkPolicyObject builds the unstructured FQDNNetworkPolicy the operator owns
// for an agent. The GVK is not in the scheme -- the CRD is GKE Dataplane V2's -- which is
// the reason the disabled path reads it as unstructured and why it is worth covering
// separately from the typed NetworkPolicy beside it.
func fqdnNetworkPolicyObject(namespace, name string, owner *agentv1alpha1.PlatformAgent) *unstructured.Unstructured {
	u := &unstructured.Unstructured{}
	u.SetGroupVersionKind(schema.GroupVersionKind{
		Group:   "networking.gke.io",
		Version: "v1alpha1",
		Kind:    "FQDNNetworkPolicy",
	})
	u.SetNamespace(namespace)
	u.SetName(name)
	if owner != nil {
		u.SetOwnerReferences([]metav1.OwnerReference{{
			APIVersion: "kubeagents.x-k8s.io/v1alpha1",
			Kind:       "PlatformAgent",
			Name:       owner.Name,
			UID:        owner.UID,
			Controller: ptr.To(true),
		}})
	}
	return u
}

func TestReconcileNetworkPolicy_Disabled_DeletesOwnedOnly(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
			UID:       types.UID("1234-5678"),
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				NetworkPolicy: &agentv1alpha1.NetworkPolicySpec{
					Enabled: ptr.To(false),
				},
			},
		},
	}

	// 1. Owned NetworkPolicy (should be deleted)
	ownedNetpol := &networkingv1.NetworkPolicy{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-gateway-netpol",
			Namespace: "test-ns",
			OwnerReferences: []metav1.OwnerReference{
				{
					APIVersion: "kubeagents.x-k8s.io/v1alpha1",
					Kind:       "PlatformAgent",
					Name:       agent.Name,
					UID:        agent.UID,
					Controller: ptr.To(true),
				},
			},
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, ownedNetpol).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	// Created through the client rather than seeded with WithObjects: the
	// FQDNNetworkPolicy GVK is not in the scheme, and Create is the path that
	// registers it, the same one the reconciler takes on the enabled path.
	ownedFQDN := fqdnNetworkPolicyObject("test-ns", "test-agent-fqdn-netpol", agent)
	if err := cl.Create(ctx, ownedFQDN); err != nil {
		t.Fatalf("failed to seed owned FQDNNetworkPolicy: %v", err)
	}

	r := &PlatformAgentReconciler{
		Client:    cl,
		APIReader: cl,
		Scheme:    scheme,
	}

	profile := r.resolveNetpolProfile(ctx, agent)
	if profile.Generated {
		t.Fatalf("expected profile.Generated=false when enabled=false")
	}

	if err := r.reconcileNetworkPolicy(ctx, agent, profile, "", false); err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	checkNetpol := &networkingv1.NetworkPolicy{}
	err := cl.Get(ctx, types.NamespacedName{Name: ownedNetpol.Name, Namespace: ownedNetpol.Namespace}, checkNetpol)
	if !errors.IsNotFound(err) {
		t.Errorf("expected owned NetworkPolicy to be deleted, got err=%v", err)
	}

	// 2. Owned FQDNNetworkPolicy (should be deleted). The docs promise enabled:false
	// removes both policies the operator owns; without this the FQDN half could stop
	// matching its owner reference and keep domain filtering on for an agent whose
	// policy management was switched off, with the suite green.
	checkFQDN := fqdnNetworkPolicyObject("test-ns", "test-agent-fqdn-netpol", nil)
	err = cl.Get(ctx, types.NamespacedName{Name: ownedFQDN.GetName(), Namespace: ownedFQDN.GetNamespace()}, checkFQDN)
	if !errors.IsNotFound(err) {
		t.Errorf("expected owned FQDNNetworkPolicy to be deleted, got err=%v", err)
	}

	// 3. Non-owned NetworkPolicy with same name (should NOT be deleted)
	foreignNetpol := &networkingv1.NetworkPolicy{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-gateway-netpol",
			Namespace: "test-ns",
		},
	}
	clForeign := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, foreignNetpol).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	foreignFQDN := fqdnNetworkPolicyObject("test-ns", "test-agent-fqdn-netpol", nil)
	if err := clForeign.Create(ctx, foreignFQDN); err != nil {
		t.Fatalf("failed to seed foreign FQDNNetworkPolicy: %v", err)
	}

	rForeign := &PlatformAgentReconciler{
		Client:    clForeign,
		APIReader: clForeign,
		Scheme:    scheme,
	}

	if err := rForeign.reconcileNetworkPolicy(ctx, agent, profile, "", false); err != nil {
		t.Fatalf("reconcileNetworkPolicy failed: %v", err)
	}

	err = clForeign.Get(ctx, types.NamespacedName{Name: foreignNetpol.Name, Namespace: foreignNetpol.Namespace}, checkNetpol)
	if err != nil {
		t.Errorf("expected unowned/foreign NetworkPolicy to be preserved, got err=%v", err)
	}

	// 4. Non-owned FQDNNetworkPolicy with the same name (should NOT be deleted).
	checkForeignFQDN := fqdnNetworkPolicyObject("test-ns", "test-agent-fqdn-netpol", nil)
	err = clForeign.Get(ctx, types.NamespacedName{Name: foreignFQDN.GetName(), Namespace: foreignFQDN.GetNamespace()}, checkForeignFQDN)
	if err != nil {
		t.Errorf("expected unowned/foreign FQDNNetworkPolicy to be preserved, got err=%v", err)
	}
}

func TestReconcileNetworkPolicy_StatusReporting(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				NetworkPolicy: &agentv1alpha1.NetworkPolicySpec{
					DNSClusterIPs: []string{"10.200.0.10"},
					MetadataDaemon: &agentv1alpha1.MetadataDaemonSpec{
						Endpoint: "169.254.169.245",
					},
				},
			},
		},
	}

	dep := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-gateway",
			Namespace: "test-ns",
		},
		Status: appsv1.DeploymentStatus{
			ReadyReplicas: 1,
		},
	}

	// The other two workloads Ready depends on. This test is about what the
	// NetworkPolicy status fields say, so it wants the phase to reach Ready — and
	// since the credential-broker split that takes all three, because a gateway on
	// its own is an agent that can run no command. readSplitWorkloads reads them.
	shell := &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-shell",
			Namespace: "test-ns",
		},
		Status: appsv1.StatefulSetStatus{ReadyReplicas: 1},
	}
	broker := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-credential-proxy",
			Namespace: "test-ns",
		},
		Status: appsv1.DeploymentStatus{ReadyReplicas: 1},
	}

	// And the A2A stack, which Ready waits on as well.
	objects := append(a2aStackUp(agent), agent, dep, shell, broker, a2aGatewayWorkload(agent, 1))
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(objects...).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client:    cl,
		APIReader: cl,
		Scheme:    scheme,
	}

	profile := r.resolveNetpolProfile(ctx, agent)
	phase, _, err := r.updateStatusReady(ctx, agent, "http://otel:4318", "Spec", profile, a2aStateFrom(t, ctx, r, agent))
	if err != nil {
		t.Fatalf("updateStatusReady failed: %v", err)
	}
	if phase != "Ready" {
		t.Errorf("got phase %q, want Ready", phase)
	}

	if !agent.Status.NetworkPolicy.Generated {
		t.Errorf("expected Status.NetworkPolicy.Generated to be true")
	}
	if agent.Status.NetworkPolicy.DNSClusterIPsSource != "Spec" {
		t.Errorf("got DNSClusterIPsSource %q, want Spec", agent.Status.NetworkPolicy.DNSClusterIPsSource)
	}
	if !reflect.DeepEqual(agent.Status.NetworkPolicy.DNSClusterIPs, []string{"10.200.0.10"}) {
		t.Errorf("got DNSClusterIPs %v, want [10.200.0.10]", agent.Status.NetworkPolicy.DNSClusterIPs)
	}
	if agent.Status.NetworkPolicy.MetadataDaemonIP != "169.254.169.245" {
		t.Errorf("got MetadataDaemonIP %q, want 169.254.169.245", agent.Status.NetworkPolicy.MetadataDaemonIP)
	}
	if agent.Status.NetworkPolicy.MetadataDaemonPort != metadataDaemonDefaultPort {
		t.Errorf("got MetadataDaemonPort %d, want %d", agent.Status.NetworkPolicy.MetadataDaemonPort, metadataDaemonDefaultPort)
	}
	if agent.Status.NetworkPolicy.MetadataDaemonIPSource != "Spec" {
		t.Errorf("got MetadataDaemonIPSource %q, want Spec", agent.Status.NetworkPolicy.MetadataDaemonIPSource)
	}
}

// TestReconcileNetworkPolicy_StatusReporting_Disabled covers the one state
// status.networkPolicy.generated exists to express.
//
// Generated deliberately carries no omitempty: encoding/json drops a false bool
// under omitempty, so a disabled agent would serialise as `networkPolicy: {}` and
// an operator asking "is the operator managing my policy?" would get silence.
// That choice is defended by a comment in common_types.go and by nothing else --
// re-adding omitempty during a cleanup looks like tidying up next to the field's
// five omitempty neighbours, and every existing assertion is on Generated == true,
// which omitempty does not touch. The JSON check below is the tripwire.
//
// The DNS and metadata assertions cover the same reconcile's early return:
// resolveNetpolProfile bails before either ladder runs when enabled is false, so a
// Spec pin that is set here must still report nothing.
func TestReconcileNetworkPolicy_StatusReporting_Disabled(t *testing.T) {
	scheme := setupScheme()
	ctx := context.Background()

	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent",
			Namespace: "test-ns",
		},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{
				NetworkPolicy: &agentv1alpha1.NetworkPolicySpec{
					Enabled: ptr.To(false),
					// Set, and must still not be reported: the early return
					// precedes the DNS ladder.
					DNSClusterIPs: []string{"10.200.0.10"},
					MetadataDaemon: &agentv1alpha1.MetadataDaemonSpec{
						Endpoint: "169.254.169.245",
					},
				},
			},
		},
	}

	dep := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-gateway",
			Namespace: "test-ns",
		},
		Status: appsv1.DeploymentStatus{
			ReadyReplicas: 1,
		},
	}

	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, dep).
		WithStatusSubresource(agent).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()

	r := &PlatformAgentReconciler{
		Client:    cl,
		APIReader: cl,
		Scheme:    scheme,
	}

	profile := r.resolveNetpolProfile(ctx, agent)
	if _, _, err := r.updateStatusReady(ctx, agent, "http://otel:4318", "Spec", profile, a2aProvisionState{}); err != nil {
		t.Fatalf("updateStatusReady failed: %v", err)
	}

	stored := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}, stored); err != nil {
		t.Fatalf("failed to read the agent back: %v", err)
	}

	netpol := stored.Status.NetworkPolicy
	if netpol.Generated {
		t.Errorf("got Status.NetworkPolicy.Generated=true, want false for enabled=false")
	}
	if len(netpol.DNSClusterIPs) != 0 {
		t.Errorf("got DNSClusterIPs %v, want none: the DNS ladder never runs when generation is off", netpol.DNSClusterIPs)
	}
	if netpol.DNSClusterIPsSource != "" {
		t.Errorf("got DNSClusterIPsSource %q, want empty", netpol.DNSClusterIPsSource)
	}
	if netpol.MetadataDaemonIP != "" {
		t.Errorf("got MetadataDaemonIP %q, want empty", netpol.MetadataDaemonIP)
	}
	if netpol.MetadataDaemonIPSource != "" {
		t.Errorf("got MetadataDaemonIPSource %q, want empty", netpol.MetadataDaemonIPSource)
	}

	// The whole point of the missing omitempty: the key has to survive encoding.
	encoded, err := json.Marshal(netpol)
	if err != nil {
		t.Fatalf("failed to marshal NetworkPolicyStatus: %v", err)
	}
	if got := string(encoded); !strings.Contains(got, `"generated":false`) {
		t.Errorf("encoded status is %s, want it to carry \"generated\":false -- omitempty on Generated would erase the one state this field reports", got)
	}
}

// TestABrokenNativeSidecarIsReportedDegraded guards the status path against the
// container-list split the native sidecar introduced.
//
// The credential proxy is an init container now, so it reports into
// InitContainerStatuses. When it cannot start, the kubelet never creates the app
// containers at all and ContainerStatuses is empty -- so a status check that reads
// only the app list finds nothing wrong, PodScheduled is True, and the CR sits in
// Provisioning saying it is waiting for replicas while the pod is in
// Init:CrashLoopBackOff. That is the pod's worst failure reported as silence, and
// it is the failure this whole change makes more likely to matter, since a proxy
// that will not start now blocks the entire pod rather than one container.
func TestABrokenNativeSidecarIsReportedDegraded(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec:       agentv1alpha1.PlatformAgentSpec{},
	}
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-gateway-abc",
			Namespace: "test-ns",
			Labels:    map[string]string{"app": "test-agent-gateway"},
		},
		Status: corev1.PodStatus{
			// Exactly the shape the kubelet produces: the sidecar is stuck and no
			// app container was ever created.
			InitContainerStatuses: []corev1.ContainerStatus{{
				// A preceding init container that is merely waiting its turn.
				// Measured on a cluster: this is what the list actually looks
				// like, and reporting this entry names no fault.
				Name: "sandbox-credential-cleanup",
				State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{
					Reason: "PodInitializing",
				}},
			}, {
				Name: "envoy-credential-proxy",
				State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{
					Reason:  "ImagePullBackOff",
					Message: "Back-off pulling image",
				}},
			}},
			// Not empty while the pod is stuck in Init -- the kubelet fills this
			// in with placeholders, which is why the old code reported
			// PodInitializing rather than nothing at all.
			ContainerStatuses: []corev1.ContainerStatus{{
				Name:  "platform-agent",
				State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "PodInitializing"}},
			}},
			Conditions: []corev1.PodCondition{{Type: corev1.PodScheduled, Status: corev1.ConditionTrue}},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, pod).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	phase, reason, message := r.getDeploymentStatusDetails(context.Background(), agent, true)

	if phase != "Degraded" {
		t.Errorf("phase = %q, want Degraded -- a pod stuck in Init reports as healthy", phase)
	}
	if reason != "ImagePullBackOff" {
		t.Errorf("reason = %q, want ImagePullBackOff", reason)
	}
	if !strings.Contains(message, "envoy-credential-proxy") {
		t.Errorf("message does not name the failing container: %q", message)
	}
}

func TestInitContainerPluginStagingFailureReportsDegraded(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}

	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-gateway-abc",
			Namespace: "test-ns",
			Labels:    map[string]string{"app": "test-agent-gateway"},
		},
		Spec: corev1.PodSpec{InitContainers: []corev1.Container{{Name: "stage-custom-plugin", Command: []string{"sh", "-ec"}}}},
		Status: corev1.PodStatus{
			InitContainerStatuses: []corev1.ContainerStatus{{
				Name: "stage-custom-plugin",
				State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{
					Reason:  "CrashLoopBackOff",
					Message: "back-off 10s restarting failed container=stage-custom-plugin",
				}},
				LastTerminationState: corev1.ContainerState{
					Terminated: &corev1.ContainerStateTerminated{
						ExitCode: 127,
						Message:  "exec /bin/sh: no such file or directory",
					},
				},
			}},
			ContainerStatuses: []corev1.ContainerStatus{{
				Name:  "platform-agent",
				State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: "PodInitializing"}},
			}},
			Conditions: []corev1.PodCondition{{Type: corev1.PodScheduled, Status: corev1.ConditionTrue}},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, pod).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	phase, reason, message := r.getDeploymentStatusDetails(context.Background(), agent, true)

	if phase != "Degraded" {
		t.Errorf("phase = %q, want Degraded", phase)
	}
	if reason != "CrashLoopBackOff" {
		t.Errorf("reason = %q, want CrashLoopBackOff", reason)
	}
	if !strings.Contains(message, "stage-custom-plugin") || !strings.Contains(message, "missing /bin/sh") {
		t.Errorf("message does not diagnose missing /bin/sh: %q", message)
	}
}

func TestSyncGithubTokenMinterConfigMap(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						Org: "test-org",
					},
				},
			},
		},
	}

	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "github-token-minter-config",
			Namespace: "test-ns",
		},
		Data: map[string]string{
			"default.yaml":          "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'default-repo'\n",
			"unmanaged-static.yaml": "version: 'minty.abcxyz.dev/v2'\n",
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	ctx := context.Background()

	// 0. Sync with empty managed_repos on fresh ConfigMap — should be a no-op and preserve unmanaged-static.yaml
	err := r.syncGithubTokenMinterConfigMap(ctx, agent, "", "", "")
	if err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap with empty repos failed: %v", err)
	}

	updatedCM := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("failed to get updated ConfigMap: %v", err)
	}
	if _, exists := updatedCM.Data["unmanaged-static.yaml"]; !exists {
		t.Errorf("expected unmanaged-static.yaml to be preserved when managed_repos is empty")
	}

	// 1. Sync with managed_repos JSON: repo-1 and repo-2
	err = r.syncGithubTokenMinterConfigMap(ctx, agent, `[{"type":"github","url":"https://github.com/test-org/repo-1"},{"type":"github","url":"https://github.com/test-org/repo-2"}]`, "", "")
	if err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap failed: %v", err)
	}

	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("failed to get updated ConfigMap: %v", err)
	}

	// Verify repo-1.yaml and repo-2.yaml were created, each scoped to its own repository
	// alone: listing every managed repository in every key made the ConfigMap quadratic.
	expectedRepo1 := "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-1'\n"
	expectedRepo2 := "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-2'\n"
	if updatedCM.Data["repo-1.yaml"] != expectedRepo1 {
		t.Errorf("expected repo-1.yaml to list repo-1 alone, got %q", updatedCM.Data["repo-1.yaml"])
	}
	if updatedCM.Data["repo-2.yaml"] != expectedRepo2 {
		t.Errorf("expected repo-2.yaml to list repo-2 alone, got %q", updatedCM.Data["repo-2.yaml"])
	}

	// Verify unmanaged-static.yaml was NOT pruned
	if _, exists := updatedCM.Data["unmanaged-static.yaml"]; !exists {
		t.Errorf("expected unmanaged-static.yaml to be preserved as it is not operator-managed")
	}

	// Verify default.yaml was preserved
	expectedDefault := "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'default-repo'\n"
	if updatedCM.Data["default.yaml"] != expectedDefault {
		t.Errorf("expected default.yaml to be preserved, got %q", updatedCM.Data["default.yaml"])
	}

	// Verify annotation tracks operator-managed keys
	expectedAnn := "repo-1.yaml,repo-2.yaml"
	if ann := updatedCM.Annotations[AnnotationManagedMinterKeys]; ann != expectedAnn {
		t.Errorf("expected annotation %q, got %q", expectedAnn, ann)
	}

	// 2. Remove repo-2 from managed_repos
	err = r.syncGithubTokenMinterConfigMap(ctx, agent, `[{"type":"github","url":"https://github.com/test-org/repo-1"}]`, "", "")
	if err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap failed: %v", err)
	}

	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("failed to get updated ConfigMap: %v", err)
	}

	// Verify repo-1.yaml exists and repo-2.yaml was pruned because it was operator-managed
	if _, exists := updatedCM.Data["repo-1.yaml"]; !exists {
		t.Errorf("expected repo-1.yaml to remain present")
	}
	if _, exists := updatedCM.Data["repo-2.yaml"]; exists {
		t.Errorf("expected repo-2.yaml to be pruned after removal from managed_repos")
	}
	// Verify unmanaged-static.yaml is STILL present
	if _, exists := updatedCM.Data["unmanaged-static.yaml"]; !exists {
		t.Errorf("expected unmanaged-static.yaml to remain untouched")
	}

	expectedAnnAfter := "repo-1.yaml"
	if ann := updatedCM.Annotations[AnnotationManagedMinterKeys]; ann != expectedAnnAfter {
		t.Errorf("expected annotation %q, got %q", expectedAnnAfter, ann)
	}

	// 3. Sync with managed_repos including a cross-org repo (other-org/other-repo) — should skip creating other-repo.yaml
	err = r.syncGithubTokenMinterConfigMap(ctx, agent, `[{"type":"github","url":"https://github.com/test-org/repo-1"},{"type":"github","url":"https://github.com/other-org/other-repo"}]`, "", "")
	if err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap failed with cross-org repo: %v", err)
	}

	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("failed to get updated ConfigMap: %v", err)
	}

	if _, exists := updatedCM.Data["repo-1.yaml"]; !exists {
		t.Errorf("expected repo-1.yaml to remain present")
	}
	if _, exists := updatedCM.Data["other-repo.yaml"]; exists {
		t.Errorf("expected cross-org other-repo.yaml to be skipped")
	}

	// 4. Sync with empty Org but GitRepo set — should infer primaryOrg from GitRepo and skip cross-org repos
	agentInferred := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-inferred", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						Org:     "",
						GitRepo: "test-org/main-repo",
					},
				},
			},
		},
	}
	err = r.syncGithubTokenMinterConfigMap(ctx, agentInferred, `[{"type":"github","url":"https://github.com/test-org/repo-1"},{"type":"github","url":"https://github.com/forbidden-org/forbidden-repo"}]`, "", "")
	if err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap with inferred org failed: %v", err)
	}

	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("failed to get updated ConfigMap: %v", err)
	}

	if _, exists := updatedCM.Data["forbidden-repo.yaml"]; exists {
		t.Errorf("expected cross-org forbidden-repo.yaml to be skipped when primaryOrg is inferred from GitRepo")
	}

	// 5. The only github forge has a namespace GitHub refuses. Its primary org
	// is empty, which would accept every organisation, so the sync must leave
	// the policies as they were rather than widen them to other-org.
	before := updatedCM.DeepCopy()
	agentBadForge := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-bad-forge", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub, Namespace: "test_org"}},
				},
			},
		},
	}
	err = r.syncGithubTokenMinterConfigMap(ctx, agentBadForge, `[{"type":"github","url":"https://github.com/test-org/repo-1"},{"type":"github","url":"https://github.com/other-org/other-repo"}]`, "", "")
	if err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap with an invalid forge failed: %v", err)
	}
	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("failed to get updated ConfigMap: %v", err)
	}
	if _, exists := updatedCM.Data["other-repo.yaml"]; exists {
		t.Errorf("an invalid forge namespace must not turn the org scope off, got other-repo.yaml")
	}
	if !reflect.DeepEqual(updatedCM.Data, before.Data) {
		t.Errorf("an invalid forge namespace must leave the policies as they were, got %v", updatedCM.Data)
	}

	// 6. A valid github forge with no namespace, whose only repository the agent
	// writes to is refused: nothing accepted is left to read the organisation
	// from, so the sync must again leave the policies alone.
	agentRefusedRepo := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-refused-repo", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					Forges:       []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub}},
					Repositories: []agentv1alpha1.RepositorySpec{{Forge: "github", Repository: "test-org/in fra", Role: agentv1alpha1.RepositoryRoleGitOps}},
				},
			},
		},
	}
	if err := r.syncGithubTokenMinterConfigMap(ctx, agentRefusedRepo, `[{"type":"github","url":"https://github.com/test-org/repo-1"},{"type":"github","url":"https://github.com/other-org/other-repo"}]`, "", ""); err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap with a refused repository failed: %v", err)
	}
	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("failed to get updated ConfigMap: %v", err)
	}
	if !reflect.DeepEqual(updatedCM.Data, before.Data) {
		t.Errorf("a refused write repository must leave the policies as they were, got %v", updatedCM.Data)
	}

	// 7. A refusal must not move the organisation to what validation left
	// standing either: another forge's namespace, or a managed repository's
	// organisation. Either would scope the sync to other-org and prune the
	// policy of test-org's repository, which was working. Nor may a
	// declaration that does not resolve at all widen it: an empty organisation
	// would render a policy for other-org's repository.
	for name, integration := range map[string]agentv1alpha1.IntegrationSpec{
		"both spellings at once": {
			GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org", GitRepo: "repo-1"},
			Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub, Namespace: "test-org"}},
		},
		"a typo in the gitops forge's namespace": {
			Forges: []agentv1alpha1.ForgeSpec{
				{Name: "ours", Provider: agentv1alpha1.GitProviderGitHub, Namespace: "test-org_"},
				{Name: "upstream", Provider: agentv1alpha1.GitProviderGitHub, Namespace: "other-org"},
			},
			Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "ours", Repository: "repo-1", Role: agentv1alpha1.RepositoryRoleGitOps},
				{Forge: "upstream", Repository: "other-repo", Role: agentv1alpha1.RepositoryRoleContext},
			},
		},
		"a typo in the gitops repository": {
			Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Provider: agentv1alpha1.GitProviderGitHub}},
			Repositories: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "test-org/repo 1", Role: agentv1alpha1.RepositoryRoleGitOps},
				{Forge: "github", Repository: "other-org/other-repo", Role: agentv1alpha1.RepositoryRoleManaged},
			},
		},
	} {
		agentMoved := &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent-moved", Namespace: "test-ns"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: integration},
			},
		}
		if err := r.syncGithubTokenMinterConfigMap(ctx, agentMoved, `[{"type":"github","url":"https://github.com/test-org/repo-1"},{"type":"github","url":"https://github.com/other-org/other-repo"}]`, "", ""); err != nil {
			t.Fatalf("%s: syncGithubTokenMinterConfigMap failed: %v", name, err)
		}
		if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
			t.Fatalf("%s: failed to get updated ConfigMap: %v", name, err)
		}
		if !reflect.DeepEqual(updatedCM.Data, before.Data) {
			t.Errorf("%s must leave the policies as they were, got %v", name, updatedCM.Data)
		}
	}

	// 8. An integration block with no forge declaration at all -- chat only --
	// resolves to nil, and the sync must still run.
	agentChatOnly := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-chat-only", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{Slack: &agentv1alpha1.SlackSpec{}},
		},
	}
	if err := r.syncGithubTokenMinterConfigMap(ctx, agentChatOnly, `[{"type":"github","url":"https://github.com/test-org/repo-1"}]`, "", ""); err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap with a chat-only integration failed: %v", err)
	}
}

// Each refused repository adds a problem that can quote up to 2048 characters,
// and the CRD caps a condition message at 32768: the list must be bounded or
// the whole status write fails.
func TestGitProblemListIsBounded(t *testing.T) {
	var problems []error
	for i := 0; i < 64; i++ {
		problems = append(problems, fmt.Errorf("integration.repositories[%d].repository: %s", i, strings.Repeat("c", 4000)))
	}
	got := gitProblemList(stderrors.Join(problems...))
	if len(got) > hostPathDroppedEntryBudget+64 {
		t.Errorf("gitProblemList is %d characters, want at most about %d", len(got), hostPathDroppedEntryBudget)
	}
	if !strings.Contains(got, "repositories[0]") || !strings.Contains(got, "more") {
		t.Errorf("gitProblemList must name the first problem and count the rest, got %q", got[:200])
	}
	if one := gitProblemList(stderrors.New("integration.github.gitRepo: bad")); one != "integration.github.gitRepo: bad" {
		t.Errorf("a single problem must be listed as it is, got %q", one)
	}
}

func TestSyncGithubTokenMinterConfigMap_AdoptsPreRenderedKeys(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{
						Org: "test-org",
					},
				},
			},
		},
	}

	// Pre-rendered ConfigMap as shipped by Helm chart / Kustomize template: contains default.yaml AND repo-1.yaml
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "github-token-minter-config",
			Namespace: "test-ns",
		},
		Data: map[string]string{
			"default.yaml": "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-1'\n",
			"repo-1.yaml":  "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-1'\n",
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	// Reconcile with managed_repos containing repo-1 and repo-2
	err := r.syncGithubTokenMinterConfigMap(ctx, agent, `[{"type":"github","url":"https://github.com/test-org/repo-1"},{"type":"github","url":"https://github.com/test-org/repo-2"}]`, "", "")
	if err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap failed: %v", err)
	}

	updatedCM := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("failed to get updated ConfigMap: %v", err)
	}

	// Verify repo-1.yaml was adopted and kept at its own repository, and repo-2.yaml rendered
	// beside it listing repo-2 alone.
	expectedRepo1 := "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-1'\n"
	if updatedCM.Data["repo-1.yaml"] != expectedRepo1 {
		t.Errorf("expected pre-rendered repo-1.yaml to list repo-1 alone, got %q", updatedCM.Data["repo-1.yaml"])
	}
	expectedRepo2 := "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-2'\n"
	if updatedCM.Data["repo-2.yaml"] != expectedRepo2 {
		t.Errorf("expected repo-2.yaml to list repo-2 alone, got %q", updatedCM.Data["repo-2.yaml"])
	}

	// Verify managed keys annotation includes both repo-1.yaml and repo-2.yaml
	expectedAnn := "repo-1.yaml,repo-2.yaml"
	if ann := updatedCM.Annotations[AnnotationManagedMinterKeys]; ann != expectedAnn {
		t.Errorf("expected annotation %q, got %q", expectedAnn, ann)
	}
}

// The base template as the chart renders it since the sweep scope was added: a
// write scope, a read scope and a sweep scope, all listing the primary
// repository. Written with sigs.k8s.io/yaml in mind -- the read-only rendering
// re-marshals it with sorted keys, so the expectations below are built from a
// parse rather than from a string.
const minterTemplateWithReadScope = `version: 'minty.abcxyz.dev/v2'
rule:
  if: "assertion.iss == 'https://accounts.google.com'"
scope:
  platform-agent-scope:
    rule:
      if: "assertion.email in ['agent@example.iam.gserviceaccount.com']"
    repositories:
      - 'default-repo'
    permissions:
      contents: 'write'
      pull_requests: 'write'
      issues: 'write'
  platform-agent-read-scope:
    rule:
      if: "assertion.email in ['agent@example.iam.gserviceaccount.com']"
    repositories:
      - 'default-repo'
    permissions:
      contents: 'read'
  platform-agent-sweep-scope:
    rule:
      if: "assertion.email in ['agent@example.iam.gserviceaccount.com']"
    repositories:
      - 'default-repo'
    permissions:
      contents: 'read'
      pull_requests: 'read'
      issues: 'read'
`

// parsedMinterPolicy unmarshals a rendered policy so a test can assert on its
// structure rather than on the key order sigs.k8s.io/yaml chose.
func parsedMinterPolicy(t *testing.T, rendered string) map[string]interface{} {
	t.Helper()
	var doc map[string]interface{}
	if err := yaml.Unmarshal([]byte(rendered), &doc); err != nil {
		t.Fatalf("rendered policy does not parse: %v\n%s", err, rendered)
	}
	return doc
}

func minterPolicyScopes(t *testing.T, rendered string) map[string]interface{} {
	t.Helper()
	scopes, ok := parsedMinterPolicy(t, rendered)["scope"].(map[string]interface{})
	if !ok {
		t.Fatalf("rendered policy has no scope map:\n%s", rendered)
	}
	return scopes
}

func TestRenderReadOnlyPolicy(t *testing.T) {
	rendered, ok := renderReadOnlyPolicy(minterTemplateWithReadScope, []string{"tf-live", "tf-modules"})
	if !ok {
		t.Fatal("expected the template with a read scope to render")
	}
	doc := parsedMinterPolicy(t, rendered)
	if doc["version"] != "minty.abcxyz.dev/v2" {
		t.Errorf("expected version to be carried over, got %v", doc["version"])
	}
	if rule, _ := doc["rule"].(map[string]interface{}); rule["if"] != "assertion.iss == 'https://accounts.google.com'" {
		t.Errorf("expected the top-level rule to be carried over, got %v", doc["rule"])
	}
	scopes := minterPolicyScopes(t, rendered)
	// One scope, though the template carries three: the sweep scope reads pull
	// requests and issues, and a context repository's policy grants contents alone.
	if len(scopes) != 1 {
		t.Fatalf("expected exactly the read scope, got %v", scopes)
	}
	if _, hasSweep := scopes[minterSweepScope]; hasSweep {
		t.Errorf("a read-only policy must not carry the sweep scope, got %v", scopes)
	}
	readScope, ok := scopes["platform-agent-read-scope"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected platform-agent-read-scope, got %v", scopes)
	}
	if got := fmt.Sprint(readScope["repositories"]); got != "[tf-live tf-modules]" {
		t.Errorf("expected the context repositories, got %s", got)
	}
	if got := fmt.Sprint(readScope["permissions"]); got != "map[contents:read]" {
		t.Errorf("expected contents: read alone, got %s", got)
	}
	if rule, _ := readScope["rule"].(map[string]interface{}); rule["if"] != "assertion.email in ['agent@example.iam.gserviceaccount.com']" {
		t.Errorf("expected the scope rule to be carried over, got %v", readScope["rule"])
	}
	if strings.Contains(rendered, "write") {
		t.Errorf("a read-only policy must not carry a write permission:\n%s", rendered)
	}

	// Stable across calls: the sync compares rendered content to decide whether
	// to update, so a rendering that moved between reconciles would write on
	// every pass.
	again, _ := renderReadOnlyPolicy(minterTemplateWithReadScope, []string{"tf-live", "tf-modules"})
	if again != rendered {
		t.Errorf("rendering is not stable:\n%s\n---\n%s", rendered, again)
	}

	// A template that predates the read scope renders nothing.
	for name, template := range map[string]string{
		"write scope only": "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-1'\n",
		"no scope map":     "version: 'minty.abcxyz.dev/v2'\n",
		"not yaml":         "{{{",
		"empty":            "",
	} {
		if _, ok := renderReadOnlyPolicy(template, []string{"tf-live"}); ok {
			t.Errorf("%s: expected no rendering", name)
		}
	}
}

func TestSyncGithubTokenMinterConfigMap_ContextRepos(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"},
				},
			},
		},
	}
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "github-token-minter-config", Namespace: "test-ns"},
		Data:       map[string]string{"default.yaml": minterTemplateWithReadScope},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	key := client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}
	updatedCM := &corev1.ConfigMap{}

	managed := `[{"type":"github","url":"https://github.com/test-org/gitops"}]`

	// 1. A context repository renders a read-only key; the managed one keeps the write rendering.
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, managed, `[{"type":"github","url":"https://github.com/test-org/tf-live"}]`, ""); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	if err := cl.Get(ctx, key, updatedCM); err != nil {
		t.Fatalf("get failed: %v", err)
	}
	contextScopes := minterPolicyScopes(t, updatedCM.Data["tf-live.yaml"])
	if _, hasWrite := contextScopes["platform-agent-scope"]; hasWrite || len(contextScopes) != 1 {
		t.Errorf("expected tf-live.yaml to carry the read scope alone, got %v", contextScopes)
	}
	readScope := contextScopes["platform-agent-read-scope"].(map[string]interface{})
	if got := fmt.Sprint(readScope["repositories"]); got != "[tf-live]" {
		t.Errorf("expected tf-live.yaml to list the context repositories, got %s", got)
	}
	if got := fmt.Sprint(readScope["permissions"]); got != "map[contents:read]" {
		t.Errorf("expected contents: read, got %s", got)
	}
	managedScopes := minterPolicyScopes(t, updatedCM.Data["gitops.yaml"])
	if _, hasWrite := managedScopes["platform-agent-scope"]; !hasWrite {
		t.Errorf("expected gitops.yaml to keep the write scope, got %v", managedScopes)
	}
	if got := fmt.Sprint(managedScopes["platform-agent-scope"].(map[string]interface{})["repositories"]); got != "[gitops]" {
		t.Errorf("expected the managed policy to list managed repositories only, got %s", got)
	}
	sweepScope, hasSweep := managedScopes[minterSweepScope].(map[string]interface{})
	if !hasSweep {
		t.Fatalf("expected gitops.yaml to carry the sweep scope, got %v", managedScopes)
	}
	if got := fmt.Sprint(sweepScope["repositories"]); got != "[gitops]" {
		t.Errorf("expected the sweep scope to list managed repositories only, got %s", got)
	}
	if _, hasSweep := contextScopes[minterSweepScope]; hasSweep {
		t.Errorf("expected tf-live.yaml to carry no sweep scope, got %v", contextScopes)
	}
	if ann := updatedCM.Annotations[AnnotationManagedMinterKeys]; ann != "gitops.yaml,tf-live.yaml" {
		t.Errorf("expected both keys tracked, got %q", ann)
	}
	if updatedCM.Data["default.yaml"] != minterTemplateWithReadScope {
		t.Errorf("default.yaml must not be rewritten")
	}

	// 2. A second reconcile with the same lists changes nothing.
	before := updatedCM.ResourceVersion
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, managed, `[{"type":"github","url":"https://github.com/test-org/tf-live"}]`, ""); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	if err := cl.Get(ctx, key, updatedCM); err != nil {
		t.Fatalf("get failed: %v", err)
	}
	if updatedCM.ResourceVersion != before {
		t.Errorf("expected an unchanged ConfigMap to be left alone")
	}

	// 3. A repository in both lists is managed: write rendering, and absent from the read list.
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, managed,
		`[{"type":"github","url":"https://github.com/test-org/gitops"},{"type":"github","url":"https://github.com/test-org/tf-live"}]`, ""); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	if err := cl.Get(ctx, key, updatedCM); err != nil {
		t.Fatalf("get failed: %v", err)
	}
	if _, hasWrite := minterPolicyScopes(t, updatedCM.Data["gitops.yaml"])["platform-agent-scope"]; !hasWrite {
		t.Errorf("a repository in both lists must keep its write policy")
	}
	readScope = minterPolicyScopes(t, updatedCM.Data["tf-live.yaml"])["platform-agent-read-scope"].(map[string]interface{})
	if got := fmt.Sprint(readScope["repositories"]); got != "[tf-live]" {
		t.Errorf("expected the managed repository to stay out of the read-only list, got %s", got)
	}

	// 4. Removing the context entry prunes its key; a cross-org entry never renders one.
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, managed,
		`[{"type":"github","url":"https://github.com/other-org/tf-live"}]`, ""); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	if err := cl.Get(ctx, key, updatedCM); err != nil {
		t.Fatalf("get failed: %v", err)
	}
	if _, exists := updatedCM.Data["tf-live.yaml"]; exists {
		t.Errorf("expected tf-live.yaml pruned once the same-org entry is gone")
	}
	if ann := updatedCM.Annotations[AnnotationManagedMinterKeys]; ann != "gitops.yaml" {
		t.Errorf("expected only the managed key tracked, got %q", ann)
	}

	// 5. Context entries alone, with no managed repository, still render.
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, "",
		`[{"type":"github","url":"https://github.com/test-org/tf-live"},{"type":"github","url":"https://github.com/test-org/tf-modules"}]`, ""); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	if err := cl.Get(ctx, key, updatedCM); err != nil {
		t.Fatalf("get failed: %v", err)
	}
	for _, name := range []string{"tf-live", "tf-modules"} {
		readScope = minterPolicyScopes(t, updatedCM.Data[name+".yaml"])["platform-agent-read-scope"].(map[string]interface{})
		if got := fmt.Sprint(readScope["repositories"]); got != "["+name+"]" {
			t.Errorf("%s.yaml: expected the context repository alone, got %s", name, got)
		}
	}
	if _, exists := updatedCM.Data["gitops.yaml"]; exists {
		t.Errorf("expected gitops.yaml pruned once unregistered")
	}
}

func TestSyncGithubTokenMinterConfigMap_ContextReposNeedTheReadScope(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"},
				},
			},
		},
	}
	// A default.yaml from before the read scope existed.
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "github-token-minter-config", Namespace: "test-ns"},
		Data: map[string]string{
			"default.yaml": "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'gitops'\n",
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	if err := r.syncGithubTokenMinterConfigMap(ctx, agent,
		`[{"type":"github","url":"https://github.com/test-org/gitops"}]`,
		`[{"type":"github","url":"https://github.com/test-org/tf-live"}]`, ""); err != nil {
		t.Fatalf("sync failed: %v", err)
	}
	updatedCM := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("get failed: %v", err)
	}
	if _, exists := updatedCM.Data["tf-live.yaml"]; exists {
		t.Errorf("a template without the read scope must render no context policy; a write policy for a context repository would be worse than none")
	}
	if _, exists := updatedCM.Data["gitops.yaml"]; !exists {
		t.Errorf("the managed rendering must be unaffected")
	}
	if ann := updatedCM.Annotations[AnnotationManagedMinterKeys]; ann != "gitops.yaml" {
		t.Errorf("expected only the managed key tracked, got %q", ann)
	}
}

// A repository named `default` has a policy key equal to the base template's.
// Rendering it would overwrite default.yaml -- with the read-only policy for a
// context entry, after which the next reconcile derives every managed policy
// from a template with no write scope. Neither list may claim that key.
func TestSyncGithubTokenMinterConfigMap_NeverClaimsTheBaseTemplate(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"},
				},
			},
		},
	}
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "github-token-minter-config", Namespace: "test-ns"},
		Data:       map[string]string{"default.yaml": minterTemplateWithReadScope},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()
	key := client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}
	managed := `[{"type":"github","url":"https://github.com/test-org/gitops"}]`

	for _, lists := range []struct {
		name, managed, context string
	}{
		{"context repository named default", managed, `[{"type":"github","url":"https://github.com/test-org/default"}]`},
		{"managed repository named default", `[{"type":"github","url":"https://github.com/test-org/gitops"},{"type":"github","url":"https://github.com/test-org/default"}]`, ""},
	} {
		t.Run(lists.name, func(t *testing.T) {
			// Two reconciles: the second is the one that would read an
			// overwritten template.
			for i := 0; i < 2; i++ {
				if err := r.syncGithubTokenMinterConfigMap(ctx, agent, lists.managed, lists.context, ""); err != nil {
					t.Fatalf("sync %d failed: %v", i, err)
				}
			}
			updatedCM := &corev1.ConfigMap{}
			if err := cl.Get(ctx, key, updatedCM); err != nil {
				t.Fatalf("get failed: %v", err)
			}
			if updatedCM.Data["default.yaml"] != minterTemplateWithReadScope {
				t.Errorf("default.yaml was rewritten:\n%s", updatedCM.Data["default.yaml"])
			}
			if _, ok := minterPolicyScopes(t, updatedCM.Data["gitops.yaml"])["platform-agent-scope"]; !ok {
				t.Errorf("gitops.yaml lost its write scope: %s", updatedCM.Data["gitops.yaml"])
			}
			if ann := updatedCM.Annotations[AnnotationManagedMinterKeys]; ann != "gitops.yaml" {
				t.Errorf("expected only gitops.yaml tracked, got %q", ann)
			}
		})
	}
}

func TestReconcileGitopsStateConfigMap_SyncsContextRepos(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org", GitRepo: "test-org/gitops"},
				},
			},
		},
	}
	// The gitops-state ConfigMap as an administrator leaves it: the seeded
	// managed_repos and a hand-added context_repos.
	stateCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-gitops-state", Namespace: "test-ns"},
		Data: map[string]string{
			"managed_repos": `[{"type":"github","url":"https://github.com/test-org/gitops"}]`,
			"context_repos": `[{"type":"github","url":"https://github.com/test-org/tf-live"}]`,
		},
	}
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "github-token-minter-config", Namespace: "test-ns"},
		Data:       map[string]string{"default.yaml": minterTemplateWithReadScope},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, stateCM, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
		t.Fatalf("reconcile failed: %v", err)
	}
	updatedCM := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, updatedCM); err != nil {
		t.Fatalf("get failed: %v", err)
	}
	scopes := minterPolicyScopes(t, updatedCM.Data["tf-live.yaml"])
	if _, ok := scopes["platform-agent-read-scope"]; !ok || len(scopes) != 1 {
		t.Errorf("expected the reconcile to render tf-live.yaml read-only, got %v", scopes)
	}
	if _, ok := minterPolicyScopes(t, updatedCM.Data["gitops.yaml"])["platform-agent-scope"]; !ok {
		t.Errorf("expected the reconcile to render gitops.yaml with the write scope")
	}
	// The reconcile does not touch context_repos itself.
	state := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: "test-agent-gitops-state", Namespace: "test-ns"}, state); err != nil {
		t.Fatalf("get failed: %v", err)
	}
	if state.Data["context_repos"] != stateCM.Data["context_repos"] {
		t.Errorf("context_repos must be left as the administrator wrote it, got %q", state.Data["context_repos"])
	}
}

func TestSyncGithubTokenMinterConfigMap_UnparseableListLeavesTheConfigMapAlone(t *testing.T) {
	// A hand-edited list that is not JSON must skip the sync, as it did before
	// context_repos was read: an error that read as "no repositories" would
	// prune every operator-tracked policy and break every write until the
	// JSON is repaired.
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"},
				},
			},
		},
	}
	const trackedPolicy = "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-1'\n"
	const trackedReadPolicy = "version: minty.abcxyz.dev/v2\nscope:\n  platform-agent-read-scope:\n    permissions:\n      contents: read\n    repositories:\n    - tf-live\n"
	const trackedKeys = "repo-1.yaml,tf-live.yaml"
	validManaged := `[{"type":"github","url":"https://github.com/test-org/repo-1"}]`
	validContext := `[{"type":"github","url":"https://github.com/test-org/tf-live"}]`

	cases := []struct {
		name         string
		managedRepos string
		contextRepos string
	}{
		{name: "malformed managed_repos", managedRepos: "[{", contextRepos: validContext},
		{name: "malformed context_repos", managedRepos: validManaged, contextRepos: "[{"},
		{name: "both malformed", managedRepos: "[{", contextRepos: "not json"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			minterCM := &corev1.ConfigMap{
				ObjectMeta: metav1.ObjectMeta{
					Name:        "github-token-minter-config",
					Namespace:   "test-ns",
					Annotations: map[string]string{AnnotationManagedMinterKeys: trackedKeys},
				},
				Data: map[string]string{
					"default.yaml": minterTemplateWithReadScope,
					"repo-1.yaml":  trackedPolicy,
					"tf-live.yaml": trackedReadPolicy,
				},
			}
			cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
			ctx := context.Background()

			if err := r.syncGithubTokenMinterConfigMap(ctx, agent, tc.managedRepos, tc.contextRepos, ""); err != nil {
				t.Fatalf("syncGithubTokenMinterConfigMap returned an error for an unparseable list: %v", err)
			}

			got := &corev1.ConfigMap{}
			if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, got); err != nil {
				t.Fatalf("failed to get ConfigMap: %v", err)
			}
			if got.Data["repo-1.yaml"] != trackedPolicy {
				t.Errorf("repo-1.yaml changed under an unparseable list: got %q", got.Data["repo-1.yaml"])
			}
			if got.Data["tf-live.yaml"] != trackedReadPolicy {
				t.Errorf("tf-live.yaml changed under an unparseable list: got %q", got.Data["tf-live.yaml"])
			}
			if got.Data["default.yaml"] != minterTemplateWithReadScope {
				t.Errorf("default.yaml changed under an unparseable list")
			}
			if ann := got.Annotations[AnnotationManagedMinterKeys]; ann != trackedKeys {
				t.Errorf("ownership annotation changed under an unparseable list: got %q, want %q", ann, trackedKeys)
			}
			if got.ResourceVersion != minterCM.ResourceVersion {
				t.Errorf("the ConfigMap was written (resourceVersion %s -> %s); an unparseable list must skip the sync", minterCM.ResourceVersion, got.ResourceVersion)
			}
		})
	}
}

func TestSyncGithubTokenMinterConfigMap_AnUnreadableEntryKeepsEveryTrackedPolicy(t *testing.T) {
	// repo-x's entry is a spelling an earlier release rewrote and this one
	// refuses. Nothing says which tracked policy it was, so the sync must not
	// prune -- here that would revoke repo-x's working policy -- while it still
	// adds the policy for a repository it can read.
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"},
				},
			},
		},
	}
	const trackedPolicy = "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-x'\n"
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "github-token-minter-config",
			Namespace:   "test-ns",
			Annotations: map[string]string{AnnotationManagedMinterKeys: "repo-x.yaml"},
		},
		Data: map[string]string{
			"default.yaml": minterTemplateWithReadScope,
			"repo-x.yaml":  trackedPolicy,
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	managed := `[{"type":"github","url":"ssh://git@github.com:test-org/repo-x"},{"type":"github","url":"https://github.com/test-org/repo-1"}]`
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, managed, "", ""); err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap() = %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, got); err != nil {
		t.Fatalf("failed to get ConfigMap: %v", err)
	}
	if got.Data["repo-x.yaml"] != trackedPolicy {
		t.Errorf("repo-x.yaml was pruned or rewritten while an entry could not be read: got %q", got.Data["repo-x.yaml"])
	}
	if !strings.Contains(got.Annotations[AnnotationManagedMinterKeys], "repo-x.yaml") {
		t.Errorf("repo-x.yaml dropped from the ownership annotation: %q", got.Annotations[AnnotationManagedMinterKeys])
	}
	if _, ok := got.Data["repo-1.yaml"]; !ok {
		t.Error("repo-1.yaml was not added; an unreadable entry must stop only the pruning")
	}
}

// A credential in a hand-written entry stays out of the operator's log, from
// an entry it cannot read and from one it reads but skips for its organisation.
func TestMinterBareReposLogsNoEntryValue(t *testing.T) {
	const secret = "ghp_notarealtoken"
	var logged strings.Builder
	logger := funcr.New(func(prefix, args string) { logged.WriteString(args + "\n") }, funcr.Options{Verbosity: 1})
	repos := `[{"type":"github","url":"https://x:` + secret + `@github.com:test-org/held"},` +
		`{"type":"github","url":"https://x:` + secret + `@github.com/other-org/app"},` +
		`{"type":"gitlab","url":"https://x:` + secret + `@gitlab.com/g/p"},` +
		`{"type":"github","url":"https://github.com/test-org/repo-1"}]`
	bare, unreadable, err := minterBareRepos(logger, repos, "test-org", agentv1alpha1.DefaultGitHubHost, gitopsStateManagedReposKey)
	if err != nil {
		t.Fatalf("minterBareRepos() = %v", err)
	}
	if !slices.Equal(bare, []string{"repo-1"}) || !slices.Equal(unreadable, []string{"managed_repos[0]"}) {
		t.Errorf("minterBareRepos() = (%v, %v), expected ([repo-1], [managed_repos[0]])", bare, unreadable)
	}
	if strings.Contains(logged.String(), secret) {
		t.Errorf("log quotes an entry's credential:\n%s", logged.String())
	}
}

// The unreadable entries are named by list and index, so the message is
// bounded whatever the ConfigMap holds; past minterHeldEntriesShown it counts
// the rest.
func TestMinterHeldMessageNamesEntriesByPosition(t *testing.T) {
	msg := minterHeldMessage("held-gitops-state", []string{"managed_repos[0]", "managed_repos[3]", "context_repos[1]", "context_repos[2]"})
	for _, want := range []string{"managed_repos[0]", "managed_repos[3]", "context_repos[1]", "and 1 more"} {
		if !strings.Contains(msg, want) {
			t.Errorf("message = %q, expected it to contain %q", msg, want)
		}
	}
	if strings.Contains(msg, "context_repos[2]") {
		t.Errorf("message = %q names more than %d entries", msg, minterHeldEntriesShown)
	}
}

// The agent reads a URL through urlsplit, which drops a query and a fragment,
// does not check a port and allowlists no scheme, so it uses these entries. The minter counts
// them too, rather than holding every policy for an entry that works.
func TestMinterBareReposReadsWhatTheAgentReads(t *testing.T) {
	repos := `[{"type":"github","url":"https://github.com/test-org/repo-q?ref=main"},` +
		`{"type":"github","url":"https://github.com/test-org/repo-f#main"},` +
		`{"type":"github","url":"https://x@github.com:99999/test-org/repo-p?a#b"},` +
		// urlsplit's hostname ends at the first colon, whatever follows it.
		`{"type":"github","url":"https://github.com:abc/test-org/repo-a"},` +
		`{"type":"github","url":"https://github.com:owner/test-org/repo-o"},` +
		// urlsplit deletes tabs and line breaks before it splits.
		`{"type":"github","url":"https://github.com/test-org/repo-t\t?x"},` +
		`{"type":"github","url":"git+ssh://git@github.com/test-org/re\npo-n"},` +
		// The agent's bound counts code points, not bytes.
		`{"type":"github","url":"git+ssh://` + strings.Repeat("é", 200) + `@github.com/test-org/repo-u"},` +
		// urlsplit allowlists no scheme.
		`{"type":"github","url":"git+ssh://git@github.com/test-org/repo-g"},` +
		`{"type":"github","url":"file://github.com/test-org/repo-l"},` +
		// One segment once the slot is gone, which the agent skips too.
		`{"type":"github","url":"https://github.com:test-org/one"},` +
		// Dropping the query leaves no repository, as it does for the agent.
		`{"type":"github","url":"https://github.com?x=/test-org/gone"},` +
		// A `#` ends the authority, so the host is evil.example either way.
		`{"type":"github","url":"https://evil.example#@github.com/test-org/evil"},` +
		// No host, and over the agent's length bound: the agent skips both.
		`{"type":"github","url":"file:///github.com/test-org/nohost"},` +
		`{"type":"github","url":"https://github.com/test-org/long?` + strings.Repeat("x", agentRepoRefMaxLength) + `"},` +
		// A bracket without its pair in the netloc is an invalid IPv6 URL to
		// urlsplit, wherever it sits.
		`{"type":"github","url":"https://[x@github.com/test-org/open"},` +
		`{"type":"github","url":"git+ssh://a]b@github.com/test-org/close"},` +
		`{"type":"github","url":"https://[TOKEN]@github.com/test-org/paired"}]`
	bare, unreadable, err := minterBareRepos(logr.Discard(), repos, "test-org", agentv1alpha1.DefaultGitHubHost, gitopsStateManagedReposKey)
	if err != nil {
		t.Fatalf("minterBareRepos() = %v", err)
	}
	if want := []string{"repo-a", "repo-f", "repo-g", "repo-l", "repo-n", "repo-o", "repo-p", "repo-q", "repo-t", "repo-u"}; !slices.Equal(bare, want) {
		t.Errorf("bare = %v, expected %v", bare, want)
	}
	if want := []string{"managed_repos[10]", "managed_repos[11]", "managed_repos[12]", "managed_repos[13]", "managed_repos[14]", "managed_repos[15]", "managed_repos[16]", "managed_repos[17]"}; !slices.Equal(unreadable, want) {
		t.Errorf("unreadable = %v, expected %v", unreadable, want)
	}
}

// On a GitHub Enterprise Server install the minter mints for the declared
// host: its entries resolve there; a bare name, which the agent skips, and a
// github.com entry, which is another host's, are skipped without holding
// pruning; and an entry on a third host is still unreadable.
func TestMinterBareReposResolvesOnTheGitHubEnterpriseHost(t *testing.T) {
	repos := `[{"type":"github","url":"https://ghe.example.com/test-org/repo-1"},` +
		`{"type":"github","url":"test-org/repo-2"},` +
		`{"type":"github","url":"https://GHE.example.com/test-org/repo-3.git"},` +
		`{"type":"github","url":"https://github.com/test-org/dotcom"},` +
		`{"type":"github","url":"https://ghe.example.com:8443/test-org/with-port"},` +
		`{"type":"github","url":"https://ghe.other.example/test-org/elsewhere"}]`
	bare, unreadable, err := minterBareRepos(logr.Discard(), repos, "test-org", "ghe.example.com", gitopsStateManagedReposKey)
	if err != nil {
		t.Fatalf("minterBareRepos() = %v", err)
	}
	if want := []string{"repo-1", "repo-3"}; !slices.Equal(bare, want) {
		t.Errorf("bare = %v, expected %v", bare, want)
	}
	if want := []string{"managed_repos[5]"}; !slices.Equal(unreadable, want) {
		t.Errorf("unreadable = %v, expected %v", unreadable, want)
	}
}

// The minter's host comes from the declaration: github.com with none, the
// GitHub Enterprise Server host when a GitHub forge declares one.
func TestMinterGitHubHost(t *testing.T) {
	agent := &agentv1alpha1.PlatformAgent{}
	if got := minterGitHubHost(agent); got != agentv1alpha1.DefaultGitHubHost {
		t.Errorf("minterGitHubHost(no integration) = %q", got)
	}
	agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
		Forges: []agentv1alpha1.ForgeSpec{
			{Name: "ghe", Provider: "github", Host: "GHE.example.com", Namespace: "test-org"},
		},
	}}
	if got := minterGitHubHost(agent); got != "ghe.example.com" {
		t.Errorf("minterGitHubHost(GHES forge) = %q, expected ghe.example.com", got)
	}
}

// TestReconcile_ARefusedDeclarationHoldsGitHubOrgAndLogsNoValue drives the
// reconcile wiring TestARefusedGitHubScopeKeepsTheLiveGitHubOrg cannot: the
// held organisation reaches the applied gateway, and the warning names the
// refused field without writing its token to the log.
func TestReconcile_ARefusedDeclarationHoldsGitHubOrgAndLogsNoValue(t *testing.T) {
	scheme := setupScheme()
	const secret = "ghp_notarealtoken"
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "held", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{GitRepo: "https://x:" + secret + "@github.com:gke-labs/infra"},
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
		},
	}
	live := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: "held-gateway", Namespace: "test-ns"},
		Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{
			Containers: []corev1.Container{{
				Name: appNamePlatformAgent,
				Env:  []corev1.EnvVar{{Name: "GITHUB_ORG", Value: "gke-labs"}},
			}},
		}}},
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, live, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: "held", Namespace: "test-ns"}}
	var logged strings.Builder
	ctx := logr.NewContext(context.Background(), funcr.New(func(prefix, args string) { logged.WriteString(args + "\n") }, funcr.Options{}))
	for range 2 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile() = %v", err)
		}
	}

	dep := &appsv1.Deployment{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(live), dep); err != nil {
		t.Fatalf("get gateway: %v", err)
	}
	if got, _ := envValue(containerNamed(t, dep, appNamePlatformAgent), "GITHUB_ORG"); got != "gke-labs" {
		t.Errorf("applied GITHUB_ORG = %q, expected the held gke-labs", got)
	}
	if strings.Contains(logged.String(), secret) {
		t.Errorf("reconcile log quotes the refused value's credential:\n%s", logged.String())
	}
	if !strings.Contains(logged.String(), "integration.github.gitRepo") {
		t.Errorf("reconcile log does not name the refused field:\n%s", logged.String())
	}
}

func TestReconcile_AnUnreadableEntryReportsTheHeldPruning(t *testing.T) {
	// The hold keeps repo-x's policy, which is right, but a revocation that
	// silently does not happen has to be on the status: Degraded names the
	// entry while Ready keeps what the workload says, and fixing the entry
	// clears it.
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "held", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"},
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
		},
	}
	// A hand-written clone URL with a credential, in a spelling this release
	// refuses. The blank entry ahead of it is dropped, and must not shift the
	// index the message names it by.
	const secret = "ghp_notarealtoken"
	const unreadable = "https://x:" + secret + "@github.com:test-org/repo-y"
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "held-gitops-state", Namespace: "test-ns"},
		Data: map[string]string{
			"managed_repos": `[{"type":"github","url":""},{"type":"github","url":"` + unreadable + `"},{"type":"github","url":"https://github.com/test-org/repo-1"}]`,
		},
	}
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "github-token-minter-config",
			Namespace:   "test-ns",
			Annotations: map[string]string{AnnotationManagedMinterKeys: "repo-x.yaml"},
		},
		Data: map[string]string{"default.yaml": minterTemplateWithReadScope, "repo-x.yaml": "tracked"},
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, state, minterCM, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: "held", Namespace: "test-ns"}}
	ctx := context.Background()
	reconcile := func() *agentv1alpha1.PlatformAgent {
		t.Helper()
		for range 2 {
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("Reconcile() = %v", err)
			}
		}
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, req.NamespacedName, got); err != nil {
			t.Fatalf("get agent: %v", err)
		}
		return got
	}

	got := reconcile()
	degraded := meta.FindStatusCondition(got.Status.Conditions, "Degraded")
	if degraded == nil || degraded.Status != metav1.ConditionTrue || degraded.Reason != conditionReasonMinterPruningHeld {
		t.Fatalf("Degraded = %v, expected True/%s", degraded, conditionReasonMinterPruningHeld)
	}
	if !strings.Contains(degraded.Message, "managed_repos[1]") {
		t.Errorf("Degraded message %q does not name the held entry by its position", degraded.Message)
	}
	if strings.Contains(degraded.Message, secret) {
		t.Errorf("Degraded message %q quotes the entry's credential", degraded.Message)
	}
	if ready := meta.FindStatusCondition(got.Status.Conditions, "Ready"); ready == nil || ready.Reason == conditionReasonMinterPruningHeld {
		t.Errorf("Ready = %v; the hold is reported on Degraded only", ready)
	}
	if got.Status.Phase == "Degraded" {
		t.Error("phase is Degraded; the workload is not")
	}

	fixed := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(state), fixed); err != nil {
		t.Fatalf("get state: %v", err)
	}
	fixed.Data["managed_repos"] = `[{"type":"github","url":"https://github.com/test-org/repo-1"}]`
	if err := cl.Update(ctx, fixed); err != nil {
		t.Fatalf("update state: %v", err)
	}
	got = reconcile()
	if degraded := meta.FindStatusCondition(got.Status.Conditions, "Degraded"); degraded != nil {
		t.Errorf("Degraded = %v after the entry was fixed, expected none", degraded)
	}
	minter := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(minterCM), minter); err != nil {
		t.Fatalf("get minter: %v", err)
	}
	if _, ok := minter.Data["repo-x.yaml"]; ok {
		t.Error("repo-x.yaml was not pruned once every entry read")
	}
}

func TestReconcile_AHeldPruningOutranksARefusedCredentialProxyOverride(t *testing.T) {
	// A refused proxy override leaves the proxy at the operator's defaults; a
	// held pruning leaves a write policy in place. Degraded carries one
	// reason, and it is the one that reports lost function. Once the entry is
	// fixed the proxy refusal surfaces, so it was ranked, not dropped.
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "held", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			AgentSpec: agentv1alpha1.AgentSpec{Deployment: &agentv1alpha1.DeploymentSpec{
				CredentialProxy: &agentv1alpha1.CredentialProxySpec{Resources: &corev1.ResourceRequirements{
					Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("512Mi")},
				}},
			}},
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"},
				},
			},
			Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
		},
	}
	state := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "held-gitops-state", Namespace: "test-ns"},
		Data: map[string]string{
			"managed_repos": `[{"type":"github","url":"https://x:y@github.com:test-org/repo-y"},{"type":"github","url":"https://github.com/test-org/repo-1"}]`,
		},
	}
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "github-token-minter-config",
			Namespace:   "test-ns",
			Annotations: map[string]string{AnnotationManagedMinterKeys: "repo-x.yaml"},
		},
		Data: map[string]string{"default.yaml": minterTemplateWithReadScope, "repo-x.yaml": "tracked"},
	}
	cl := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(agent, state, minterCM, shellSandboxKeysSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
		Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(64)}
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: "held", Namespace: "test-ns"}}
	ctx := context.Background()
	degradedReason := func() string {
		t.Helper()
		for range 2 {
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatalf("Reconcile() = %v", err)
			}
		}
		got := &agentv1alpha1.PlatformAgent{}
		if err := cl.Get(ctx, req.NamespacedName, got); err != nil {
			t.Fatalf("get agent: %v", err)
		}
		degraded := meta.FindStatusCondition(got.Status.Conditions, "Degraded")
		if degraded == nil || degraded.Status != metav1.ConditionTrue {
			t.Fatalf("Degraded = %v, expected True", degraded)
		}
		return degraded.Reason
	}

	if got := degradedReason(); got != conditionReasonMinterPruningHeld {
		t.Errorf("Degraded reason = %s, expected %s over the refused proxy override", got, conditionReasonMinterPruningHeld)
	}

	fixed := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(state), fixed); err != nil {
		t.Fatalf("get state: %v", err)
	}
	fixed.Data["managed_repos"] = `[{"type":"github","url":"https://github.com/test-org/repo-1"}]`
	if err := cl.Update(ctx, fixed); err != nil {
		t.Fatalf("update state: %v", err)
	}
	if got := degradedReason(); got != conditionReasonInvalidCredentialProxyResources {
		t.Errorf("Degraded reason = %s after the entry was fixed, expected %s", got, conditionReasonInvalidCredentialProxyResources)
	}
}

func TestSyncGithubTokenMinterConfigMap_AnotherForgesEntryDoesNotHoldPruning(t *testing.T) {
	// A gitlab-typed entry is not an unreadable GitHub spelling: repo-x left
	// managed_repos, so its tracked policy is pruned as it would be without
	// the gitlab entry, and the entry gets no policy of its own.
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
				IntegrationSpec: agentv1alpha1.IntegrationSpec{
					GitHub: &agentv1alpha1.GitHubSpec{Org: "test-org"},
				},
			},
		},
	}
	minterCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:        "github-token-minter-config",
			Namespace:   "test-ns",
			Annotations: map[string]string{AnnotationManagedMinterKeys: "repo-x.yaml"},
		},
		Data: map[string]string{
			"default.yaml": minterTemplateWithReadScope,
			"repo-x.yaml":  "version: 'minty.abcxyz.dev/v2'\nscope:\n  platform-agent-scope:\n    repositories:\n      - 'repo-x'\n",
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, minterCM).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	managed := `[{"type":"github","url":"https://github.com/test-org/repo-1"},{"type":"gitlab","url":"https://gitlab.com/test-org/project"}]`
	contextRepos := `[{"type":"gitlab","url":"https://gitlab.com/test-org/docs"}]`
	if err := r.syncGithubTokenMinterConfigMap(ctx, agent, managed, contextRepos, ""); err != nil {
		t.Fatalf("syncGithubTokenMinterConfigMap() = %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(ctx, client.ObjectKey{Name: "github-token-minter-config", Namespace: "test-ns"}, got); err != nil {
		t.Fatalf("failed to get ConfigMap: %v", err)
	}
	if _, ok := got.Data["repo-x.yaml"]; ok {
		t.Error("repo-x.yaml survived: a gitlab-typed entry held the pruning")
	}
	if _, ok := got.Data["repo-1.yaml"]; !ok {
		t.Error("repo-1.yaml was not added")
	}
	for _, key := range []string{"project.yaml", "docs.yaml"} {
		if _, ok := got.Data[key]; ok {
			t.Errorf("%s was rendered for a gitlab-typed entry", key)
		}
	}
}

type mockAutopilotDiscovery struct {
	discovery.DiscoveryInterface
	serverVersionErr  error
	serverVersionInfo *version.Info
	serverGroupsErr   error
	serverGroupsList  *metav1.APIGroupList
	resourcesErr      map[string]error
	resourcesList     map[string]*metav1.APIResourceList
}

func (m *mockAutopilotDiscovery) ServerVersion() (*version.Info, error) {
	if m.serverVersionErr != nil {
		return nil, m.serverVersionErr
	}
	if m.serverVersionInfo != nil {
		return m.serverVersionInfo, nil
	}
	return &version.Info{Major: "1", Minor: "35"}, nil
}

func (m *mockAutopilotDiscovery) ServerGroups() (*metav1.APIGroupList, error) {
	if m.serverGroupsErr != nil {
		return nil, m.serverGroupsErr
	}
	if m.serverGroupsList != nil {
		return m.serverGroupsList, nil
	}
	return &metav1.APIGroupList{}, nil
}

func (m *mockAutopilotDiscovery) ServerResourcesForGroupVersion(groupVersion string) (*metav1.APIResourceList, error) {
	if m.resourcesErr != nil {
		if err, ok := m.resourcesErr[groupVersion]; ok {
			return nil, err
		}
	}
	if m.resourcesList != nil {
		if rl, ok := m.resourcesList[groupVersion]; ok {
			return rl, nil
		}
	}
	return nil, errors.NewNotFound(schema.GroupResource{Group: "auto.gke.io", Resource: "resource"}, groupVersion)
}

func TestIsGKEAutopilot(t *testing.T) {
	tests := []struct {
		name            string
		dc              discovery.DiscoveryInterface
		wantIsAutopilot bool
		wantDetermined  bool
	}{
		{
			name:            "nil discovery client",
			dc:              nil,
			wantIsAutopilot: false,
			wantDetermined:  false,
		},
		{
			name: "transient error on ServerGroups",
			dc: &mockAutopilotDiscovery{
				serverGroupsErr: fmt.Errorf("connection refused"),
			},
			wantIsAutopilot: false,
			wantDetermined:  false,
		},
		{
			name: "non-autopilot cluster without auto.gke.io",
			dc: &mockAutopilotDiscovery{
				serverGroupsList: &metav1.APIGroupList{
					Groups: []metav1.APIGroup{
						{Name: "apps", Versions: []metav1.GroupVersionForDiscovery{{GroupVersion: "apps/v1", Version: "v1"}}},
					},
				},
			},
			wantIsAutopilot: false,
			wantDetermined:  true,
		},
		{
			name: "autopilot cluster with v1beta1 allowlistedworkloads",
			dc: &mockAutopilotDiscovery{
				serverGroupsList: &metav1.APIGroupList{
					Groups: []metav1.APIGroup{
						{
							Name: "auto.gke.io",
							Versions: []metav1.GroupVersionForDiscovery{
								{GroupVersion: "auto.gke.io/v1beta1", Version: "v1beta1"},
							},
						},
					},
				},
				resourcesList: map[string]*metav1.APIResourceList{
					"auto.gke.io/v1beta1": {
						GroupVersion: "auto.gke.io/v1beta1",
						APIResources: []metav1.APIResource{{Name: "allowlistedworkloads"}},
					},
				},
			},
			wantIsAutopilot: true,
			wantDetermined:  true,
		},
		{
			name: "autopilot cluster with v1 allowlistedworkloads",
			dc: &mockAutopilotDiscovery{
				serverGroupsList: &metav1.APIGroupList{
					Groups: []metav1.APIGroup{
						{
							Name: "auto.gke.io",
							Versions: []metav1.GroupVersionForDiscovery{
								{GroupVersion: "auto.gke.io/v1", Version: "v1"},
							},
						},
					},
				},
				resourcesList: map[string]*metav1.APIResourceList{
					"auto.gke.io/v1": {
						GroupVersion: "auto.gke.io/v1",
						APIResources: []metav1.APIResource{{Name: "allowlistedworkloads"}},
					},
				},
			},
			wantIsAutopilot: true,
			wantDetermined:  true,
		},
		{
			name: "gke standard with auto.gke.io but lacking allowlistedworkloads",
			dc: &mockAutopilotDiscovery{
				serverGroupsList: &metav1.APIGroupList{
					Groups: []metav1.APIGroup{
						{
							Name: "auto.gke.io",
							Versions: []metav1.GroupVersionForDiscovery{
								{GroupVersion: "auto.gke.io/v1", Version: "v1"},
							},
						},
					},
				},
				resourcesList: map[string]*metav1.APIResourceList{
					"auto.gke.io/v1": {
						GroupVersion: "auto.gke.io/v1",
						APIResources: []metav1.APIResource{{Name: "workloadallowlists"}},
					},
				},
			},
			wantIsAutopilot: false,
			wantDetermined:  true,
		},
		{
			name: "transient error on ServerResourcesForGroupVersion propagates undetermined",
			dc: &mockAutopilotDiscovery{
				serverGroupsList: &metav1.APIGroupList{
					Groups: []metav1.APIGroup{
						{
							Name: "auto.gke.io",
							Versions: []metav1.GroupVersionForDiscovery{
								{GroupVersion: "auto.gke.io/v1", Version: "v1"},
							},
						},
					},
				},
				resourcesErr: map[string]error{
					"auto.gke.io/v1": fmt.Errorf("503 Service Unavailable"),
				},
			},
			wantIsAutopilot: false,
			wantDetermined:  false,
		},
		{
			name: "not found on first version falls back to next version",
			dc: &mockAutopilotDiscovery{
				serverGroupsList: &metav1.APIGroupList{
					Groups: []metav1.APIGroup{
						{
							Name: "auto.gke.io",
							Versions: []metav1.GroupVersionForDiscovery{
								{GroupVersion: "auto.gke.io/v1", Version: "v1"},
								{GroupVersion: "auto.gke.io/v2", Version: "v2"},
							},
						},
					},
				},
				resourcesErr: map[string]error{
					"auto.gke.io/v1": errors.NewNotFound(schema.GroupResource{Group: "auto.gke.io", Resource: "resource"}, "v1"),
				},
				resourcesList: map[string]*metav1.APIResourceList{
					"auto.gke.io/v2": {
						GroupVersion: "auto.gke.io/v2",
						APIResources: []metav1.APIResource{{Name: "allowlistedworkloads"}},
					},
				},
			},
			wantIsAutopilot: true,
			wantDetermined:  true,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			gotIsAutopilot, gotDetermined := isGKEAutopilot(tc.dc)
			if gotIsAutopilot != tc.wantIsAutopilot || gotDetermined != tc.wantDetermined {
				t.Errorf("isGKEAutopilot() = (%v, %v), want (%v, %v)",
					gotIsAutopilot, gotDetermined, tc.wantIsAutopilot, tc.wantDetermined)
			}
		})
	}
}

// TestSameManagedRepoComparesIdentityNotSpelling covers the dedup that decides
// whether the seeded GitOps repository is already in the state ConfigMap. A
// string comparison made `https://github.com/gke-labs/kube-agents.git` and
// `git@github.com:gke-labs/kube-agents.git` two entries for one repository, and
// the agent then held two write locks on the same remote.
func TestSameManagedRepoComparesIdentityNotSpelling(t *testing.T) {
	seeded := agentv1alpha1.ManagedRepoEntry{
		Type: agentv1alpha1.GitProviderGitHub,
		URL:  "https://github.com/gke-labs/kube-agents",
	}
	same := []string{
		"https://github.com/gke-labs/kube-agents",
		"https://github.com/gke-labs/kube-agents.git",
		"git@github.com:gke-labs/kube-agents.git",
		"ssh://git@github.com/gke-labs/kube-agents",
		"http://github.com/gke-labs/kube-agents",
		"gke-labs/kube-agents",
		"github.com/gke-labs/kube-agents",
		// The agent trims the separator run after a lifted host, so this is
		// the seeded repository to it too.
		"github.com//gke-labs/kube-agents",
		"HTTPS://GitHub.com/gke-labs/kube-agents",
	}
	for _, url := range same {
		t.Run(url, func(t *testing.T) {
			existing := agentv1alpha1.ManagedRepoEntry{Type: agentv1alpha1.GitProviderGitHub, URL: url}
			if !sameManagedRepo(existing, seeded) {
				t.Errorf("sameManagedRepo(%q, %q) = false, expected true", url, seeded.URL)
			}
		})
	}

	different := []agentv1alpha1.ManagedRepoEntry{
		{Type: agentv1alpha1.GitProviderGitHub, URL: "https://github.com/gke-labs/other"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: "https://github.com/other/kube-agents"},
		// GitHub folds case, but the agent's `--repo` allowlists compare the
		// spelling, so this entry does not stand in for the declared one.
		{Type: agentv1alpha1.GitProviderGitHub, URL: "https://github.com/GKE-Labs/Kube-Agents"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: "GKE-Labs/kube-agents"},
		// A different forge is a different repository however the paths line up,
		// and an unresolvable spelling must not collapse into the seeded entry.
		{Type: "gitlab", URL: "https://gitlab.com/gke-labs/kube-agents"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: "not a url at all"},
		// The agent reads a GitHub entry only on github.com, so another spelling
		// of the host is not the seeded repository: it is one the agent skips.
		{Type: agentv1alpha1.GitProviderGitHub, URL: "https://www.github.com/gke-labs/kube-agents"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: "ssh://git@ssh.github.com/gke-labs/kube-agents"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: "www.github.com/gke-labs/kube-agents"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: "ssh.github.com/gke-labs/kube-agents"},
		// The agent matches the type exactly, so this entry is one it skips even
		// though the URL is the seeded one byte for byte.
		{Type: "GitHub", URL: "https://github.com/gke-labs/kube-agents"},
		// git and this parser read the host after the last `@`, the agent after
		// the first, so it reads this one as host `b@github.com` and skips it.
		{Type: agentv1alpha1.GitProviderGitHub, URL: "a@b@github.com:gke-labs/kube-agents"},
		// The provider drops the user before lifting a schemeless host; the
		// agent lifts only a bare `github.com/`, so it skips this one.
		{Type: agentv1alpha1.GitProviderGitHub, URL: "git@github.com/gke-labs/kube-agents"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: "x-access-token@github.com//gke-labs/kube-agents"},
		// An empty user, or a colon ahead of the `@`, is no user the agent
		// reads: it takes `@github.com` or `:x@github.com` as the host.
		{Type: agentv1alpha1.GitProviderGitHub, URL: "@github.com:gke-labs/kube-agents"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: ":x@github.com/gke-labs/kube-agents"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: ":@github.com/gke-labs/kube-agents"},
		// The agent refuses a value over 256 characters before it parses it, so
		// a long credential in the userinfo makes an entry it skips.
		{Type: agentv1alpha1.GitProviderGitHub, URL: "https://x-access-token:" + strings.Repeat("t", 240) + "@github.com/gke-labs/kube-agents"},
		// U+0130 lowers to `i` under Unicode case mapping, but it is another
		// host on the wire, and the agent's str.lower() does not fold it.
		{Type: agentv1alpha1.GitProviderGitHub, URL: "https://gİthub.com/gke-labs/kube-agents"},
		// urlsplit refuses a bracket without its pair, the userinfo included.
		{Type: agentv1alpha1.GitProviderGitHub, URL: "https://[x@github.com/gke-labs/kube-agents"},
		{Type: agentv1alpha1.GitProviderGitHub, URL: "https://a]b@github.com/gke-labs/kube-agents"},
		// Paired, the agent still refuses it: the host must then be an
		// address literal.
		{Type: agentv1alpha1.GitProviderGitHub, URL: "https://[TOKEN]@github.com/gke-labs/kube-agents"},
	}
	for _, existing := range different {
		t.Run(existing.Type+" "+existing.URL, func(t *testing.T) {
			if sameManagedRepo(existing, seeded) {
				t.Errorf("sameManagedRepo(%+v, %q) = true, expected false", existing, seeded.URL)
			}
		})
	}
}

func TestClusterImageVolumeSupport_TransientFailureFailsClosedWithoutCaching(t *testing.T) {
	// When K8s >= 1.35 but isGKEAutopilot suffers a transient error, clusterImageVolumeSupport
	// must return supported=false, determined=false (fails closed and not cached).
	dc := &mockAutopilotDiscovery{
		serverVersionInfo: &version.Info{Major: "1", Minor: "35"},
		serverGroupsList: &metav1.APIGroupList{
			Groups: []metav1.APIGroup{
				{
					Name:     "auto.gke.io",
					Versions: []metav1.GroupVersionForDiscovery{{GroupVersion: "auto.gke.io/v1", Version: "v1"}},
				},
			},
		},
		resourcesErr: map[string]error{
			"auto.gke.io/v1": fmt.Errorf("timeout"),
		},
	}

	supported, determined := clusterImageVolumeSupport(dc)
	if supported || determined {
		t.Errorf("clusterImageVolumeSupport() = (%v, %v), want (false, false) on transient discovery failure", supported, determined)
	}
}

func TestGetDeploymentStatusDetails_TerminatingPodSkipped(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}

	now := metav1.Now()
	// Terminating pod with exit code 143 (SIGTERM)
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:              "test-agent-gateway-old",
			Namespace:         "test-ns",
			Labels:            map[string]string{"app": "test-agent-gateway"},
			DeletionTimestamp: &now,
			Finalizers:        []string{"kubernetes.io/dummy"},
		},
		Status: corev1.PodStatus{
			ContainerStatuses: []corev1.ContainerStatus{{
				Name: "platform-agent",
				State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{
					ExitCode: 143,
					Reason:   "Error",
				}},
			}},
			Conditions: []corev1.PodCondition{{Type: corev1.PodScheduled, Status: corev1.ConditionTrue}},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, pod).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	phase, _, _ := r.getDeploymentStatusDetails(context.Background(), agent, true)
	// Terminating pod must be skipped, leaving default phase Provisioning.
	if phase == "Degraded" {
		t.Errorf("getDeploymentStatusDetails returned Degraded for a terminating pod")
	}
}

func TestGetDeploymentStatusDetails_NonStagingTerminatedIgnored(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}

	// Active pod with non-staging container terminated (not yet restarted into waiting)
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-gateway-xyz",
			Namespace: "test-ns",
			Labels:    map[string]string{"app": "test-agent-gateway"},
		},
		Status: corev1.PodStatus{
			ContainerStatuses: []corev1.ContainerStatus{{
				Name: "platform-agent",
				State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{
					ExitCode: 143,
					Reason:   "Error",
				}},
			}},
			Conditions: []corev1.PodCondition{{Type: corev1.PodScheduled, Status: corev1.ConditionTrue}},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, pod).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	phase, _, _ := r.getDeploymentStatusDetails(context.Background(), agent, true)
	// Non-staging container terminated should not trigger Degraded in getDeploymentStatusDetails.
	if phase == "Degraded" {
		t.Errorf("getDeploymentStatusDetails returned Degraded for non-staging terminated container")
	}
}

func TestGetDeploymentStatusDetails_StagingInitTerminatedReportsDegraded(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
	}

	// Active pod where stage-custom-plugin init container terminated with code 127
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-gateway-xyz",
			Namespace: "test-ns",
			Labels:    map[string]string{"app": "test-agent-gateway"},
		},
		Spec: corev1.PodSpec{InitContainers: []corev1.Container{{Name: "stage-custom-plugin", Command: []string{"sh", "-ec"}}}},
		Status: corev1.PodStatus{
			InitContainerStatuses: []corev1.ContainerStatus{{
				Name: "stage-custom-plugin",
				State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{
					ExitCode: 127,
					Reason:   "Error",
					Message:  "exec /bin/sh: no such file or directory",
				}},
			}},
			Conditions: []corev1.PodCondition{{Type: corev1.PodScheduled, Status: corev1.ConditionTrue}},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, pod).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	phase, reason, message := r.getDeploymentStatusDetails(context.Background(), agent, true)
	if phase != "Degraded" {
		t.Errorf("expected phase Degraded, got %q", phase)
	}
	if reason != "Error" {
		t.Errorf("expected reason Error, got %q", reason)
	}
	if !strings.Contains(message, "stage-custom-plugin") || !strings.Contains(message, "missing /bin/sh") {
		t.Errorf("expected message diagnosing missing /bin/sh, got %q", message)
	}
}

// TestGetDeploymentStatusDetails_A2AGatewayFaultReportsDegraded: the A2A gateway
// gates Ready (readSplitWorkloads), so its pod faults have to be nameable too.
// Unscanned, this shape reported "Waiting for Deployment test-agent-a2a-gateway
// to become ready" for as long as the fault lasted -- the same sentence the
// deliberate callout hold produces and the same one a slow scheduler produces,
// so nothing on the CR told an operator which of the three they had.
func TestGetDeploymentStatusDetails_A2AGatewayFaultReportsDegraded(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
		Spec:       agentv1alpha1.PlatformAgentSpec{Mode: ptr.To("next")},
	}

	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-agent-a2a-gateway-7d9f-abc",
			Namespace: "test-ns",
			Labels:    map[string]string{"app": "test-agent-a2a-gateway"},
		},
		Status: corev1.PodStatus{
			ContainerStatuses: []corev1.ContainerStatus{{
				Name: "gateway",
				State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{
					Reason:  "ImagePullBackOff",
					Message: "Back-off pulling image",
				}},
			}},
			Conditions: []corev1.PodCondition{{Type: corev1.PodScheduled, Status: corev1.ConditionTrue}},
		},
	}

	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, pod).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	phase, reason, message := r.getDeploymentStatusDetails(context.Background(), agent, true)

	if phase != "Degraded" {
		t.Errorf("phase = %q, want Degraded -- a gateway that cannot pull its image is a fault, not provisioning", phase)
	}
	if reason != "ImagePullBackOff" {
		t.Errorf("reason = %q, want ImagePullBackOff", reason)
	}
	if !strings.Contains(message, "test-agent-a2a-gateway-7d9f-abc") {
		t.Errorf("message does not name the faulting pod: %q", message)
	}
}

// TestReconcileGitopsStateMergesBothListsKeepingUnmodelledFields covers the
// seeding of context repositories into an existing ConfigMap. The merge used
// to re-marshal the whole list through ManagedRepoEntry, which models only
// type and url; on context_repos that would silently strip the `ref` an
// administrator pinned, the first time the CR declared one more repository.
func TestReconcileGitopsStateMergesBothListsKeepingUnmodelledFields(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "merge-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
				Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: "gke-labs"}},
				Repositories: []agentv1alpha1.RepositorySpec{
					{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps},
					{Forge: "github", Repository: "kubernetes/kubernetes", Role: agentv1alpha1.RepositoryRoleContext},
				},
			}},
		},
	}
	const pinned = `{"type":"github","url":"https://github.com/gke-labs/docs","ref":"release"}`
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "merge-agent-gitops-state", Namespace: "test-ns"},
		Data: map[string]string{
			// Already present under another spelling: must not be appended twice.
			"managed_repos": `[{"type":"github","url":"git@github.com:gke-labs/infra.git"}]`,
			"context_repos": `[` + pinned + `]`,
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}

	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
		t.Fatalf("reconcileGitopsStateConfigMap() = %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), types.NamespacedName{Name: cm.Name, Namespace: cm.Namespace}, got); err != nil {
		t.Fatal(err)
	}
	if want := `[{"type":"github","url":"git@github.com:gke-labs/infra.git"}]`; got.Data["managed_repos"] != want {
		t.Errorf("managed_repos = %s, expected it untouched: %s", got.Data["managed_repos"], want)
	}
	want := `[` + pinned + `,{"type":"github","url":"https://github.com/kubernetes/kubernetes"}]`
	if got.Data["context_repos"] != want {
		t.Errorf("context_repos = %s, expected %s", got.Data["context_repos"], want)
	}
}

// A GitOps repository the list lacks goes first. The entries carry no role and
// the agent falls back to the first managed entry for its GitOps repository,
// so appending would leave the previous one answering for it.
func TestReconcileGitopsStatePutsANewGitOpsRepositoryFirst(t *testing.T) {
	scheme := setupScheme()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "order-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{
			Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
				Forges: []agentv1alpha1.ForgeSpec{{Name: "github", Namespace: "gke-labs"}},
				Repositories: []agentv1alpha1.RepositorySpec{
					{Forge: "github", Repository: "apps", Role: agentv1alpha1.RepositoryRoleManaged},
					{Forge: "github", Repository: "infra-v2", Role: agentv1alpha1.RepositoryRoleGitOps},
				},
			}},
		},
	}
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "order-agent-gitops-state", Namespace: "test-ns"},
		Data: map[string]string{
			"managed_repos": `[{"type":"github","url":"https://github.com/gke-labs/infra"}]`,
		},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, cm).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
		t.Fatalf("reconcileGitopsStateConfigMap() = %v", err)
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(context.Background(), types.NamespacedName{Name: cm.Name, Namespace: cm.Namespace}, got); err != nil {
		t.Fatal(err)
	}
	want := `[{"type":"github","url":"https://github.com/gke-labs/infra-v2"},` +
		`{"type":"github","url":"https://github.com/gke-labs/infra"},` +
		`{"type":"github","url":"https://github.com/gke-labs/apps"}]`
	if got.Data["managed_repos"] != want {
		t.Errorf("managed_repos = %s, expected %s", got.Data["managed_repos"], want)
	}

	// Once present it is never moved: the order is the administrator's.
	if err := r.reconcileGitopsStateConfigMap(context.Background(), agent); err != nil {
		t.Fatalf("second reconcileGitopsStateConfigMap() = %v", err)
	}
	if err := cl.Get(context.Background(), types.NamespacedName{Name: cm.Name, Namespace: cm.Namespace}, got); err != nil {
		t.Fatal(err)
	}
	if got.Data["managed_repos"] != want {
		t.Errorf("second reconcile changed managed_repos to %s", got.Data["managed_repos"])
	}
}

// TestARefusedGitHubScopeKeepsTheLiveGitHubOrg covers an upgrade from a release
// that accepted a spelling this one refuses. The minter keeps its policies
// while the declaration is refused; the gateway keeps its GITHUB_ORG the same
// way, so the pod neither rolls nor loses the agent's cross-organisation guard.
func TestARefusedGitHubScopeKeepsTheLiveGitHubOrg(t *testing.T) {
	scheme := setupScheme()
	agentWith := func(gitRepo string) *agentv1alpha1.PlatformAgent {
		return &agentv1alpha1.PlatformAgent{
			ObjectMeta: metav1.ObjectMeta{Name: "test-agent", Namespace: "test-ns"},
			Spec: agentv1alpha1.PlatformAgentSpec{
				Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
					IntegrationSpec: agentv1alpha1.IntegrationSpec{
						GitHub: &agentv1alpha1.GitHubSpec{GitRepo: gitRepo},
					},
				},
			},
		}
	}
	live := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-gateway", Namespace: "test-ns"},
		Spec: appsv1.DeploymentSpec{Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{
			Containers: []corev1.Container{{
				Name: appNamePlatformAgent,
				Env:  []corev1.EnvVar{{Name: "GITHUB_ORG", Value: "gke-labs"}},
			}},
		}}},
	}
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(live).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
	ctx := context.Background()

	for _, refused := range []string{
		"https://github.com:gke-labs/infra",
		"ssh://git@github.com:gke-labs/infra",
	} {
		agent := agentWith(refused)
		held, err := r.heldGitHubOrg(ctx, agent)
		if err != nil || held != "gke-labs" {
			t.Errorf("%s: heldGitHubOrg() = %q, %v, expected the live gke-labs", refused, held, err)
		}
		dep := buildDeployment(agent, "", "", "", "", nil, renderOptions{heldGitHubOrg: held})
		if got, _ := envValue(containerNamed(t, dep, appNamePlatformAgent), "GITHUB_ORG"); got != "gke-labs" {
			t.Errorf("%s: rendered GITHUB_ORG = %q, expected the held gke-labs", refused, got)
		}
	}

	// A declaration that names the organisation renders its own, whatever
	// the live pod carries.
	accepted := agentWith("https://github.com/other-org/infra")
	if held, _ := r.heldGitHubOrg(ctx, accepted); held != "" {
		t.Errorf("heldGitHubOrg() = %q for an accepted declaration, expected nothing held", held)
	}
	dep := buildDeployment(accepted, "", "", "", "", nil, renderOptions{})
	if got, _ := envValue(containerNamed(t, dep, appNamePlatformAgent), "GITHUB_ORG"); got != "other-org" {
		t.Errorf("rendered GITHUB_ORG = %q, expected other-org", got)
	}

	// Nothing live holds nothing.
	empty := &PlatformAgentReconciler{Client: fake.NewClientBuilder().WithScheme(scheme).Build(), Scheme: scheme}
	if held, err := empty.heldGitHubOrg(ctx, agentWith("https://github.com:gke-labs/infra")); held != "" || err != nil {
		t.Errorf("heldGitHubOrg() = %q, %v with no live gateway, expected nothing", held, err)
	}

	// A switch renders the other workload kind while the old one still runs:
	// the old one is what holds the value. The switch that remains is the
	// replica cap: a StatefulSet a pre-cap release rendered for replicas > 1
	// over RWO storage, under a spec that now renders the Deployment.
	switched := agentWith("https://github.com:gke-labs/infra")
	switched.Spec.Deployment = &agentv1alpha1.DeploymentSpec{
		Availability: &agentv1alpha1.AvailabilitySpec{Replicas: ptr.To(int32(2))},
		Storages: []agentv1alpha1.StorageSpec{{
			Name:        "gateway-data",
			MountPath:   "/srv/gateway-data",
			AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
		}},
	}
	if useStatefulSet(switched) {
		t.Fatal("test setup: the switched agent still selects a StatefulSet past the replica cap")
	}
	liveSts := &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Name: "test-agent-gateway", Namespace: "test-ns"},
		Spec:       appsv1.StatefulSetSpec{Template: live.Spec.Template},
	}
	stsOnly := &PlatformAgentReconciler{Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(liveSts).Build(), Scheme: scheme}
	if held, err := stsOnly.heldGitHubOrg(ctx, switched); held != "gke-labs" || err != nil {
		t.Errorf("heldGitHubOrg() = %q, %v across a workload-kind switch, expected the live gke-labs", held, err)
	}

	// A read that fails is returned, never taken for "nothing live": the render
	// would drop the variable, and the next pass would read the loss back.
	failing := &PlatformAgentReconciler{Scheme: scheme, Client: interceptor.NewClient(cl, interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			return errors.NewServiceUnavailable("apiserver is restarting")
		},
	})}
	if held, err := failing.heldGitHubOrg(ctx, agentWith("https://github.com:gke-labs/infra")); err == nil {
		t.Errorf("heldGitHubOrg() = %q with a failing read, expected an error", held)
	}
}

// TestReconcileGitopsStateGitOpsRepo covers the gitops_repo key: the fleet
// audit reads it to choose the repository for its ledger issue when several
// repositories are managed. Each forge gets the key, in the form of its
// managed_repos entry, and the key goes away when no repository has role
// gitops.
func TestReconcileGitopsStateGitOpsRepo(t *testing.T) {
	gitlabToken := &agentv1alpha1.ForgeCredentialsRef{Name: "gitlab-token"}
	cases := []struct {
		name   string
		forges []agentv1alpha1.ForgeSpec
		want   string
	}{
		{
			name:   "github.com",
			forges: []agentv1alpha1.ForgeSpec{{Name: "vcs", Provider: "github", Namespace: "acme"}},
			want:   `{"type":"github","url":"https://github.com/acme/infra"}`,
		},
		{
			name:   "GitLab",
			forges: []agentv1alpha1.ForgeSpec{{Name: "vcs", Provider: "gitlab", Host: "gitlab.example.com", Namespace: "acme", CredentialsRef: gitlabToken}},
			want:   `{"type":"gitlab","url":"https://gitlab.example.com/acme/infra"}`,
		},
		{
			name:   "GitHub Enterprise Server",
			forges: []agentv1alpha1.ForgeSpec{{Name: "vcs", Provider: "github", Host: "ghe.example.com", Namespace: "acme"}},
			want:   `{"type":"github","url":"https://ghe.example.com/acme/infra"}`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			scheme := setupScheme()
			cl := fake.NewClientBuilder().WithScheme(scheme).Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(8)}
			ctx := context.Background()
			agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "repo-agent", Namespace: "test-ns"}}
			declare := func(gitopsRole string) {
				agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: agentv1alpha1.IntegrationSpec{
					Forges: tc.forges,
					Repositories: []agentv1alpha1.RepositorySpec{
						{Forge: "vcs", Repository: "infra", Role: gitopsRole},
						{Forge: "vcs", Repository: "terraform", Role: agentv1alpha1.RepositoryRoleManaged},
					},
				}}
			}
			read := func() (string, bool) {
				var cm corev1.ConfigMap
				if err := cl.Get(ctx, client.ObjectKey{Name: "repo-agent-gitops-state", Namespace: "test-ns"}, &cm); err != nil {
					t.Fatalf("get: %v", err)
				}
				value, ok := cm.Data[gitopsStateGitOpsRepoKey]
				return value, ok
			}

			// Created with the key.
			declare(agentv1alpha1.RepositoryRoleGitOps)
			if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
				t.Fatal(err)
			}
			if got, _ := read(); got != tc.want {
				t.Errorf("gitops_repo on create = %q, expected %q", got, tc.want)
			}

			// Removed when the role goes away.
			declare(agentv1alpha1.RepositoryRoleManaged)
			if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
				t.Fatal(err)
			}
			if got, ok := read(); ok {
				t.Errorf("gitops_repo = %q stayed after no repository has role gitops", got)
			}

			// Written again on an update, and not only on create.
			declare(agentv1alpha1.RepositoryRoleGitOps)
			if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
				t.Fatal(err)
			}
			if got, _ := read(); got != tc.want {
				t.Errorf("gitops_repo on update = %q, expected %q", got, tc.want)
			}
		})
	}
}

func TestBuildGitopsStateConfigMapGitOpsRepo(t *testing.T) {
	gh := []agentv1alpha1.ForgeSpec{{Name: "github", Provider: "github", Namespace: "acme"}}
	cases := []struct {
		name string
		list []agentv1alpha1.RepositorySpec
		want string
	}{
		{
			name: "one gitops repository among managed and context ones",
			list: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "apps", Role: agentv1alpha1.RepositoryRoleManaged},
				{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps},
				{Forge: "github", Repository: "docs", Role: agentv1alpha1.RepositoryRoleContext},
			},
			want: `{"type":"github","url":"https://github.com/acme/infra"}`,
		},
		{
			name: "no gitops repository",
			list: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "apps", Role: agentv1alpha1.RepositoryRoleManaged},
				{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleManaged},
			},
		},
		{
			// The CRD refuses this; past it, neither one is the GitOps repository.
			name: "two gitops repositories",
			list: []agentv1alpha1.RepositorySpec{
				{Forge: "github", Repository: "apps", Role: agentv1alpha1.RepositoryRoleGitOps},
				{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps},
			},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "repo-agent", Namespace: "test-ns"},
				Spec: agentv1alpha1.PlatformAgentSpec{Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
					IntegrationSpec: agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: tc.list},
				}},
			}
			got, ok := buildGitopsStateConfigMap(agent).Data[gitopsStateGitOpsRepoKey]
			if tc.want == "" && ok {
				t.Errorf("gitops_repo = %q, expected no key", got)
			}
			if tc.want != "" && got != tc.want {
				t.Errorf("gitops_repo = %q, expected %q", got, tc.want)
			}
		})
	}
}

// TestReconcileGitopsStateGitOpsRepoHeldOrRemoved covers the gitops_repo key
// on an existing ConfigMap: a declaration that does not resolve, or a gitops
// repository that validation refuses, keeps the key as it is; two gitops
// repositories remove it.
func TestReconcileGitopsStateGitOpsRepoHeldOrRemoved(t *testing.T) {
	const want = `{"type":"github","url":"https://github.com/acme/infra"}`
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(16)}
	ctx := context.Background()
	gh := []agentv1alpha1.ForgeSpec{{Name: "github", Provider: "github", Namespace: "acme"}}
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Name: "held-agent", Namespace: "test-ns"}}
	declare := func(spec agentv1alpha1.IntegrationSpec) {
		agent.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{IntegrationSpec: spec}
	}
	read := func() (string, bool) {
		var cm corev1.ConfigMap
		if err := cl.Get(ctx, client.ObjectKey{Name: "held-agent-gitops-state", Namespace: "test-ns"}, &cm); err != nil {
			t.Fatalf("get: %v", err)
		}
		value, ok := cm.Data[gitopsStateGitOpsRepoKey]
		return value, ok
	}
	reconcile := func(step string) {
		if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
			t.Fatalf("%s: %v", step, err)
		}
	}

	declare(agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
		{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps},
		{Forge: "github", Repository: "terraform", Role: agentv1alpha1.RepositoryRoleManaged},
	}})
	reconcile("create")
	if got, _ := read(); got != want {
		t.Fatalf("gitops_repo = %q, expected %q", got, want)
	}

	// Both spellings at once: the declaration does not resolve.
	declare(agentv1alpha1.IntegrationSpec{
		Forges:       gh,
		Repositories: []agentv1alpha1.RepositorySpec{{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps}},
		GitHub:       &agentv1alpha1.GitHubSpec{Org: "acme", GitRepo: "other"},
	})
	reconcile("unresolved")
	if got, _ := read(); got != want {
		t.Errorf("gitops_repo = %q after a declaration that does not resolve, expected it kept at %q", got, want)
	}

	// A gitops repository that validation refuses.
	declare(agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
		{Forge: "github", Repository: "acme/in fra", Role: agentv1alpha1.RepositoryRoleGitOps},
		{Forge: "github", Repository: "terraform", Role: agentv1alpha1.RepositoryRoleManaged},
	}})
	reconcile("refused")
	if got, _ := read(); got != want {
		t.Errorf("gitops_repo = %q after a refused gitops repository, expected it kept at %q", got, want)
	}

	// Two gitops repositories: neither one is the GitOps repository.
	declare(agentv1alpha1.IntegrationSpec{Forges: gh, Repositories: []agentv1alpha1.RepositorySpec{
		{Forge: "github", Repository: "infra", Role: agentv1alpha1.RepositoryRoleGitOps},
		{Forge: "github", Repository: "terraform", Role: agentv1alpha1.RepositoryRoleGitOps},
	}})
	reconcile("two gitops")
	if got, ok := read(); ok {
		t.Errorf("gitops_repo = %q with two gitops repositories, expected no key", got)
	}
	reconcile("two gitops again")
	if got, ok := read(); ok {
		t.Errorf("gitops_repo = %q on the second reconcile with two gitops repositories, expected no key", got)
	}
}

// TestReconcileGitopsStateGitOpsRepoFromTheDeprecatedAlias covers a
// github.com install that install.sh renders through the deprecated github
// alias: its gitRepo is the gitops repository.
func TestReconcileGitopsStateGitOpsRepoFromTheDeprecatedAlias(t *testing.T) {
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(8)}
	ctx := context.Background()
	agent := &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "alias-agent", Namespace: "test-ns"},
		Spec: agentv1alpha1.PlatformAgentSpec{Integration: &agentv1alpha1.PlatformAgentIntegrationSpec{
			IntegrationSpec: agentv1alpha1.IntegrationSpec{GitHub: &agentv1alpha1.GitHubSpec{Org: "acme", GitRepo: "infra"}},
		}},
	}
	if err := r.reconcileGitopsStateConfigMap(ctx, agent); err != nil {
		t.Fatal(err)
	}
	var cm corev1.ConfigMap
	if err := cl.Get(ctx, client.ObjectKey{Name: "alias-agent-gitops-state", Namespace: "test-ns"}, &cm); err != nil {
		t.Fatal(err)
	}
	if got, want := cm.Data[gitopsStateGitOpsRepoKey], `{"type":"github","url":"https://github.com/acme/infra"}`; got != want {
		t.Errorf("gitops_repo = %q, expected %q", got, want)
	}
}

// TestReconcileRendersTheCredentialProxyRequestsForTheClusterMode: Reconcile
// passes the discovered cluster mode to the proxy builder, so an Autopilot
// cluster gets the Autopilot requests and a Standard one keeps the defaults.
func TestReconcileRendersTheCredentialProxyRequestsForTheClusterMode(t *testing.T) {
	autopilot := &mockAutopilotDiscovery{
		serverGroupsList: &metav1.APIGroupList{Groups: []metav1.APIGroup{{
			Name:     "auto.gke.io",
			Versions: []metav1.GroupVersionForDiscovery{{GroupVersion: "auto.gke.io/v1", Version: "v1"}},
		}}},
		resourcesList: map[string]*metav1.APIResourceList{"auto.gke.io/v1": {
			GroupVersion: "auto.gke.io/v1", APIResources: []metav1.APIResource{{Name: "allowlistedworkloads"}},
		}},
	}
	tests := []struct {
		name     string
		dc       discovery.DiscoveryInterface
		wantCPU  string
		wantMem  string
		wantType string
	}{
		{name: "standard", dc: &mockAutopilotDiscovery{}, wantCPU: "500m", wantMem: "1Gi", wantType: credentialProxyClusterTypeStandard},
		{name: "autopilot", dc: autopilot, wantCPU: "2", wantMem: "2Gi", wantType: credentialProxyClusterTypeAutopilot},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			scheme := setupScheme()
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "test-agent-proxy-mode", Namespace: "test-ns"},
				Spec: agentv1alpha1.PlatformAgentSpec{
					Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
				},
			}
			cl := fake.NewClientBuilder().
				WithScheme(scheme).
				WithObjects(agent, shellSandboxKeysSecret(agent)).
				WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
				WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
				Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(64), DiscoveryClient: tt.dc}
			req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
			ctx := context.Background()
			for i := range 2 {
				if _, err := r.Reconcile(ctx, req); err != nil {
					t.Fatalf("Reconcile %d failed: %v", i+1, err)
				}
			}
			dep := &appsv1.Deployment{}
			if err := cl.Get(ctx, client.ObjectKey{Name: credentialBrokerName(agent), Namespace: agent.Namespace}, dep); err != nil {
				t.Fatalf("get the proxy Deployment: %v", err)
			}
			proxy, found := findContainer(dep.Spec.Template.Spec, credentialProxyContainerName)
			if !found {
				t.Fatalf("no %s container in the proxy Deployment", credentialProxyContainerName)
			}
			assertQuantity(t, proxy.Resources.Requests, corev1.ResourceCPU, tt.wantCPU)
			assertQuantity(t, proxy.Resources.Requests, corev1.ResourceMemory, tt.wantMem)
			assertQuantity(t, proxy.Resources.Limits, corev1.ResourceCPU, "2")
			if got := dep.Annotations[credentialProxyClusterTypeAnnotation]; got != tt.wantType {
				t.Errorf("%s = %q, want %q", credentialProxyClusterTypeAnnotation, got, tt.wantType)
			}
			if _, onPod := dep.Spec.Template.Annotations[credentialProxyClusterTypeAnnotation]; onPod {
				t.Errorf("%s is on the pod template, where a change restarts the proxy", credentialProxyClusterTypeAnnotation)
			}
		})
	}
}

// TestReconcileKeepsTheRunningProxyRequestsWhileDiscoveryFails: when
// discovery cannot say whether the cluster is Autopilot, Reconcile renders the
// proxy at the cluster type the running proxy was rendered for: the one its
// cluster-type annotation records, or, on a Deployment without one, the one
// whose requests it carries. So a failed check after an operator restart does
// not restart the proxy. With no proxy yet it renders the Standard requests.
func TestReconcileKeepsTheRunningProxyRequestsWhileDiscoveryFails(t *testing.T) {
	lowerMemory := &corev1.ResourceRequirements{Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("1536Mi")}}
	cpuOnly := &corev1.ResourceRequirements{Requests: corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("2")}}
	cpuHalf := &corev1.ResourceRequirements{Requests: corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("500m")}}
	memory2Gi := &corev1.ResourceRequirements{Requests: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("2Gi")}}
	bothRequests := &corev1.ResourceRequirements{Requests: corev1.ResourceList{corev1.ResourceCPU: resource.MustParse("1"), corev1.ResourceMemory: resource.MustParse("1Gi")}}
	tests := []struct {
		name      string
		resources *corev1.ResourceRequirements
		running   *bool
		// editedMeanwhile renders the running proxy without the CR's override,
		// as before a CR edit made while discovery fails; runningResources, when
		// set, is the override the running proxy was rendered from instead.
		editedMeanwhile  bool
		runningResources *corev1.ResourceRequirements
		unannotated      bool
		wantCPU          string
		wantMem          string
		// wantType is the cluster-type annotation after the reconcile; "" is
		// none. A guess from the requests is never recorded.
		wantType string
	}{
		{name: "running at the Autopilot requests", running: ptr.To(true), wantCPU: "2", wantMem: "2Gi", wantType: credentialProxyClusterTypeAutopilot},
		{name: "running at the Standard requests", running: ptr.To(false), wantCPU: "500m", wantMem: "1Gi", wantType: credentialProxyClusterTypeStandard},
		{name: "no proxy yet", running: nil, wantCPU: "500m", wantMem: "1Gi"},
		// The annotation holds across a CR edit that moves the requests, which
		// the request comparison cannot follow.
		{name: "Autopilot, the CR edited meanwhile", resources: lowerMemory, running: ptr.To(true), editedMeanwhile: true, wantCPU: "1500m", wantMem: "1536Mi", wantType: credentialProxyClusterTypeAutopilot},
		// A Standard proxy at 500m / 2Gi (requests.memory 2Gi), whose CR now
		// sets only requests.cpu 500m: the new CR's Autopilot render is also
		// 500m / 2Gi, so only the annotation keeps it Standard.
		{
			name: "Standard, the CR edited meanwhile", resources: cpuHalf, running: ptr.To(false), editedMeanwhile: true,
			runningResources: memory2Gi, wantCPU: "500m", wantMem: "1Gi", wantType: credentialProxyClusterTypeStandard,
		},
		// A Deployment an older operator wrote has no annotation, so its
		// requests decide.
		{name: "unannotated, at the Autopilot requests", running: ptr.To(true), unannotated: true, wantCPU: "2", wantMem: "2Gi"},
		{name: "unannotated, at the Standard requests", running: ptr.To(false), unannotated: true, wantCPU: "500m", wantMem: "1Gi"},
		// requests.cpu 2 on Standard runs at 2 / 1Gi: the CPU matches the
		// Autopilot render (2 / 2Gi) and the memory does not, so it is Standard.
		{name: "unannotated, only the CPU matches the Autopilot render", resources: cpuOnly, running: ptr.To(false), unannotated: true, wantCPU: "2", wantMem: "1Gi"},
		// A CR that sets both requests renders the same on either type, so the
		// comparison matches Autopilot on a Standard proxy; that guess must not
		// be written down, or a later CR edit would render the Autopilot
		// defaults while discovery still fails.
		{name: "unannotated, the requests match both renders", resources: bothRequests, running: ptr.To(false), unannotated: true, wantCPU: "1", wantMem: "1Gi"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			scheme := setupScheme()
			agent := &agentv1alpha1.PlatformAgent{
				ObjectMeta: metav1.ObjectMeta{Name: "test-agent-proxy-mode", Namespace: "test-ns"},
				Spec: agentv1alpha1.PlatformAgentSpec{
					Harness: &agentv1alpha1.HarnessSpec{ProjectID: "test-project", Location: "us-central1", ClusterName: "test-cluster"},
				},
			}
			if tt.resources != nil {
				agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{CredentialProxy: &agentv1alpha1.CredentialProxySpec{Resources: tt.resources}}
			}
			objs := []client.Object{agent, shellSandboxKeysSecret(agent)}
			if tt.running != nil {
				source := agent.DeepCopy()
				if tt.editedMeanwhile {
					source.Spec.Deployment = nil
					if tt.runningResources != nil {
						source.Spec.Deployment = &agentv1alpha1.DeploymentSpec{CredentialProxy: &agentv1alpha1.CredentialProxySpec{Resources: tt.runningResources}}
					}
				}
				live := buildCredentialProxyDeploymentForPlugins(source, "policy-hash", nil, allBrokerCallersOwned, credentialProxyProfileConfig{}, *tt.running)
				if tt.unannotated {
					delete(live.Annotations, credentialProxyClusterTypeAnnotation)
				}
				objs = append(objs, live)
			}
			cl := fake.NewClientBuilder().
				WithScheme(scheme).
				WithObjects(objs...).
				WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
				WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
				Build()
			failing := &mockAutopilotDiscovery{serverGroupsErr: fmt.Errorf("503 Service Unavailable")}
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(64), DiscoveryClient: failing}
			req := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(agent)}
			ctx := context.Background()
			for i := range 2 {
				if _, err := r.Reconcile(ctx, req); err != nil {
					t.Fatalf("Reconcile %d failed: %v", i+1, err)
				}
			}
			if r.autopilotResolved {
				t.Fatal("an undetermined discovery answer was cached")
			}
			dep := &appsv1.Deployment{}
			if err := cl.Get(ctx, client.ObjectKey{Name: credentialBrokerName(agent), Namespace: agent.Namespace}, dep); err != nil {
				t.Fatalf("get the proxy Deployment: %v", err)
			}
			proxy, found := findContainer(dep.Spec.Template.Spec, credentialProxyContainerName)
			if !found {
				t.Fatalf("no %s container in the proxy Deployment", credentialProxyContainerName)
			}
			assertQuantity(t, proxy.Resources.Requests, corev1.ResourceCPU, tt.wantCPU)
			assertQuantity(t, proxy.Resources.Requests, corev1.ResourceMemory, tt.wantMem)
			if got := dep.Annotations[credentialProxyClusterTypeAnnotation]; got != tt.wantType {
				t.Errorf("%s = %q, want %q", credentialProxyClusterTypeAnnotation, got, tt.wantType)
			}
		})
	}
}

func TestSlackConnectedFalseSetsDegradedWhileKeepingReadyTrue(t *testing.T) {
	r, stored, state := settledA2AInstall(t)
	ctx := context.Background()
	// Mark all rendered Deployments and StatefulSets ready so updateStatusReady
	// reaches Ready=True / Phase=Ready before SlackConnected=False is evaluated.
	var deps appsv1.DeploymentList
	if err := r.List(ctx, &deps, client.InNamespace(stored.Namespace)); err != nil {
		t.Fatal(err)
	}
	for i := range deps.Items {
		d := &deps.Items[i]
		want := int32(1)
		if d.Spec.Replicas != nil && *d.Spec.Replicas > want {
			want = *d.Spec.Replicas
		}
		d.Status.Replicas = want
		d.Status.ReadyReplicas = want
		d.Status.AvailableReplicas = want
		if err := r.Status().Update(ctx, d); err != nil {
			t.Fatal(err)
		}
	}
	var stss appsv1.StatefulSetList
	if err := r.List(ctx, &stss, client.InNamespace(stored.Namespace)); err != nil {
		t.Fatal(err)
	}
	for i := range stss.Items {
		s := &stss.Items[i]
		want := int32(1)
		if s.Spec.Replicas != nil && *s.Spec.Replicas > want {
			want = *s.Spec.Replicas
		}
		s.Status.Replicas = want
		s.Status.ReadyReplicas = want
		if err := r.Status().Update(ctx, s); err != nil {
			t.Fatal(err)
		}
	}

	stored.Spec.Integration = &agentv1alpha1.PlatformAgentIntegrationSpec{
		Slack: &agentv1alpha1.SlackSpec{Enabled: ptr.To(true)},
	}
	if err := r.Update(ctx, stored); err != nil {
		t.Fatal(err)
	}
	meta.SetStatusCondition(&stored.Status.Conditions, metav1.Condition{
		Type:               slackConnectedConditionType,
		Status:             metav1.ConditionFalse,
		Reason:             slackConnectedReasonFailed,
		Message:            slackConnectedFailedMessage,
		ObservedGeneration: stored.Generation,
	})
	if err := r.Status().Update(ctx, stored); err != nil {
		t.Fatal(err)
	}

	phase, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state)
	if err != nil {
		t.Fatal(err)
	}
	if phase != readyPhase || stored.Status.Phase != readyPhase {
		t.Fatalf("phase = %q / %q, want %q (conditions: %+v)", phase, stored.Status.Phase, readyPhase, stored.Status.Conditions)
	}
	ready := meta.FindStatusCondition(stored.Status.Conditions, readyConditionType)
	if ready == nil || ready.Status != metav1.ConditionTrue {
		t.Fatalf("Ready = %+v, want True", ready)
	}
	degraded := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType)
	if degraded == nil || degraded.Status != metav1.ConditionTrue || degraded.Reason != conditionReasonSlackConnectionFailed || degraded.Message != slackConnectedFailedMessage {
		t.Fatalf("Degraded = %+v, want True/%s with SlackConnected message", degraded, conditionReasonSlackConnectionFailed)
	}

	// Ranks above spec resource refusals (InvalidCredentialProxyResources).
	stored.Spec.Deployment = &agentv1alpha1.DeploymentSpec{CredentialProxy: &agentv1alpha1.CredentialProxySpec{
		Resources: &corev1.ResourceRequirements{Limits: corev1.ResourceList{corev1.ResourceMemory: resource.MustParse("1Mi")}},
	}}
	if err := r.Update(ctx, stored); err != nil {
		t.Fatal(err)
	}
	if _, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state); err != nil {
		t.Fatal(err)
	}
	if d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType); d == nil || d.Reason != conditionReasonSlackConnectionFailed {
		t.Fatalf("Degraded with spec resource refusal = %+v, want %s to outrank resource refusal", d, conditionReasonSlackConnectionFailed)
	}

	// Ranks below A2ABusStreamsMissing.
	meta.SetStatusCondition(&stored.Status.Conditions, metav1.Condition{
		Type:    busStreamsPresentConditionType,
		Status:  metav1.ConditionFalse,
		Reason:  busStreamsReasonMissing,
		Message: "Missing from the A2A bus: TASKS.",
	})
	if _, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state); err != nil {
		t.Fatal(err)
	}
	if d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType); d == nil || d.Reason != conditionReasonA2ABusStreamsMissing {
		t.Fatalf("Degraded with missing bus streams = %+v, want %s to outrank %s", d, conditionReasonA2ABusStreamsMissing, conditionReasonSlackConnectionFailed)
	}

	// When BusStreamsPresent recovers and SlackConnected turns True, Degraded falls back to the resource refusal, then clears once valid.
	meta.RemoveStatusCondition(&stored.Status.Conditions, busStreamsPresentConditionType)
	meta.SetStatusCondition(&stored.Status.Conditions, metav1.Condition{
		Type:               slackConnectedConditionType,
		Status:             metav1.ConditionTrue,
		Reason:             slackConnectedReasonConnected,
		Message:            slackConnectedUpMessage,
		ObservedGeneration: stored.Generation,
	})
	if _, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state); err != nil {
		t.Fatal(err)
	}
	if d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType); d == nil || d.Reason != conditionReasonInvalidCredentialProxyResources {
		t.Fatalf("Degraded after Slack recovery with invalid resources = %+v, want %s", d, conditionReasonInvalidCredentialProxyResources)
	}

	stored.Spec.Deployment = nil
	if err := r.Update(ctx, stored); err != nil {
		t.Fatal(err)
	}
	if _, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state); err != nil {
		t.Fatal(err)
	}
	if d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType); d != nil {
		t.Fatalf("Degraded after Slack and resource recovery = %+v, want removed", d)
	}
}
