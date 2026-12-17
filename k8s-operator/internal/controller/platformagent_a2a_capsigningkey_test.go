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
	"slices"
	"strings"
	"testing"

	"github.com/nats-io/nkeys"
	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The capability-signing key (#9150): generated once, a keypair apart from
// the task- and session-signing keys, its seed mounted by the A2A gateway
// alone, and its public half in the verifier's environment.

func TestTheCapSigningKeyIsGeneratedOnceAndKeptApart(t *testing.T) {
	r, cl, agent := taskSigningTestReconciler(t)
	ctx := context.Background()

	first, err := r.ensureA2ACapSigningKeySecret(ctx, agent)
	if err != nil {
		t.Fatalf("ensure: %v", err)
	}
	if !nkeys.IsValidPublicClusterKey(first.Public) || !strings.HasPrefix(first.Seed, "SC") {
		t.Errorf("the key is not a cluster key: public %q", first.Public)
	}
	again, err := r.ensureA2ACapSigningKeySecret(ctx, agent)
	if err != nil || *again != *first {
		t.Fatalf("the key changed on a second reconcile (%v); a new key refuses every entry already signed", err)
	}
	task, err := r.ensureA2ATaskSigningKeySecret(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	session, err := r.ensureA2ASessionSigningKeySecret(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	if task.Public == first.Public || session.Public == first.Public {
		t.Fatal("the capability-signing key is another signing key")
	}

	secret := &corev1.Secret{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-a2a-cap-signing-key", Namespace: "test-ns"}, secret); err != nil {
		t.Fatalf("the capability-signing Secret was not created: %v", err)
	}
	if !metav1.IsControlledBy(secret, agent) {
		t.Error("the capability-signing Secret is not owned by the PlatformAgent, so nothing reclaims it")
	}
	if string(secret.Data[a2aCapSigningSeedKey]) != first.Seed || len(secret.Data) != 2 {
		t.Errorf("the Secret's data %v is not the seed and its public half", secretDataKeys(secret.Data))
	}

	// Rotation: delete the Secret and the next pass makes a new key.
	if err := cl.Delete(ctx, secret); err != nil {
		t.Fatal(err)
	}
	rotated, err := r.ensureA2ACapSigningKeySecret(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	if rotated.Public == first.Public {
		t.Error("a deleted Secret came back with the same key")
	}
}

func TestAnUnownedCapSigningSecretIsRefused(t *testing.T) {
	r, cl, agent := taskSigningTestReconciler(t)
	ctx := context.Background()
	_, data, err := generateA2AClusterKey(a2aCapSigningKeySecret)
	if err != nil {
		t.Fatal(err)
	}
	planted := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-a2a-cap-signing-key", Namespace: "test-ns"}, Data: data}
	if err := cl.Create(ctx, planted); err != nil {
		t.Fatal(err)
	}
	if _, err := r.ensureA2ACapSigningKeySecret(ctx, agent); err == nil || !strings.Contains(err.Error(), "refusing to adopt unowned Secret test-ns/test-agent-a2a-cap-signing-key as the A2A capability-signing key") {
		t.Fatalf("ensure err = %v; want the unowned-Secret refusal", err)
	}
}

// The Secret is one of the reserved bus-credential Secrets, so a user volume
// naming it is refused and stripped like the others.
func TestTheCapSigningSecretIsReserved(t *testing.T) {
	if !slices.Contains(agentv1alpha1.A2ACredentialSecretNames("test-agent"), "test-agent-a2a-cap-signing-key") {
		t.Fatal("A2ACredentialSecretNames does not name the capability-signing Secret")
	}
}

// After a full reconcile the gateway Deployment is the one object that
// references the capability-signing Secret: a volume of the seed alone,
// defaultMode 0400 (0440 on the node, once the pod's FSGroup adds group
// read), mounted read-only by the gateway container, readable through that
// FSGroup, with the path in its env. Nothing else names the Secret or
// carries the seed, and the verifier carries the public half, as a value,
// and nothing more.
func TestOnlyTheGatewayHoldsTheCapSigningSeed(t *testing.T) {
	withDispatcher(t)
	r, cl, agent := taskSigningTestReconciler(t)
	ctx := context.Background()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	for i := 0; i < 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	letTheGatewayThrough(t, ctx, cl, r, req, agent)
	secretName := a2aCapSigningKeyName(agent)
	secret := &corev1.Secret{}
	if err := cl.Get(ctx, types.NamespacedName{Name: secretName, Namespace: agent.Namespace}, secret); err != nil {
		t.Fatalf("the capability-signing Secret: %v", err)
	}
	key, ok := readA2AClusterKey(secret, a2aCapSigningKeySecret)
	if !ok {
		t.Fatal("the capability-signing Secret does not read back")
	}

	gateway := &appsv1.Deployment{}
	if err := cl.Get(ctx, types.NamespacedName{Name: a2aGatewayName(agent), Namespace: agent.Namespace}, gateway); err != nil {
		t.Fatalf("the gateway was not rendered, so the walk would pass on its absence: %v", err)
	}
	spec := gateway.Spec.Template.Spec
	var seedVolumes int
	for _, v := range spec.Volumes {
		if v.Secret == nil || v.Secret.SecretName != secretName {
			continue
		}
		seedVolumes++
		if len(v.Secret.Items) != 1 || v.Secret.Items[0].Key != a2aCapSigningSeedKey || v.Secret.DefaultMode == nil || *v.Secret.DefaultMode != 0o400 {
			t.Errorf("the gateway's seed volume %+v, want the seed key alone at defaultMode 0400", v.Secret)
		}
	}
	if seedVolumes != 1 {
		t.Errorf("the gateway has %d volumes of the capability-signing Secret, want 1", seedVolumes)
	}
	if sc := spec.SecurityContext; sc == nil || sc.FSGroup == nil || sc.RunAsUser == nil || *sc.FSGroup != *sc.RunAsUser {
		t.Errorf("the gateway pod's security context %+v: without FSGroup set to its user's group, the seed is unreadable to it", sc)
	}
	var mounted bool
	for _, c := range append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...) {
		for _, m := range c.VolumeMounts {
			if m.Name != a2aCapSigningSeedVolume {
				continue
			}
			if c.Name != a2aGatewayContainerName || !m.ReadOnly {
				t.Errorf("container %s mounts the seed (readOnly=%v); only the gateway container may, read-only", c.Name, m.ReadOnly)
			}
			mounted = true
		}
		for _, e := range c.Env {
			if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil && e.ValueFrom.SecretKeyRef.Name == secretName {
				t.Errorf("container %s takes the capability-signing Secret as env %s; the seed is a file", c.Name, e.Name)
			}
			if e.Name == a2aCapSigningSeedFileEnvVar && (c.Name != a2aGatewayContainerName || e.Value != a2aCapSigningSeedMountPath+"/"+a2aCapSigningSeedFile) {
				t.Errorf("container %s has %s=%q", c.Name, e.Name, e.Value)
			}
		}
	}
	if !mounted {
		t.Error("the gateway container does not mount the seed")
	}

	// The verifier checks against the public half: a plain value, the one
	// derived from the seed, and only on the verifier container.
	verifier := &appsv1.Deployment{}
	if err := cl.Get(ctx, types.NamespacedName{Name: a2aVerifierName(agent), Namespace: agent.Namespace}, verifier); err != nil {
		t.Fatalf("the verifier was not rendered: %v", err)
	}
	var env []corev1.EnvVar
	for _, c := range verifier.Spec.Template.Spec.Containers {
		if c.Name == a2aVerifierContainerName {
			env = append(env, c.Env...)
		}
	}
	if value, count := envValueCount(env, a2aCapSigningKeysEnvVar); count != 1 || value != key.Public {
		t.Errorf("the verifier's %s: %d entries, value matches the key's public half = %v; want one, matching", a2aCapSigningKeysEnvVar, count, value == key.Public)
	}

	for _, list := range []client.ObjectList{
		&appsv1.DeploymentList{}, &appsv1.StatefulSetList{}, &batchv1.JobList{}, &corev1.PodList{}, &corev1.ConfigMapList{}, &corev1.SecretList{},
	} {
		if err := cl.List(ctx, list, client.InNamespace(agent.Namespace)); err != nil {
			t.Fatalf("list %T: %v", list, err)
		}
		if deps, isDeps := list.(*appsv1.DeploymentList); isDeps {
			kept := deps.Items[:0]
			for _, d := range deps.Items {
				if d.Name != gateway.Name {
					kept = append(kept, d)
				}
			}
			deps.Items = kept
		}
		if secrets, isSecrets := list.(*corev1.SecretList); isSecrets {
			for _, s := range secrets.Items {
				if s.Name == secretName {
					continue
				}
				for k, v := range s.Data {
					if strings.Contains(string(v), key.Seed) || strings.Contains(string(v), secretName) {
						t.Errorf("Secret %s key %s carries the capability-signing seed or names its Secret", s.Name, k)
					}
				}
			}
			continue
		}
		raw, err := json.Marshal(list)
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(raw), secretName) || strings.Contains(string(raw), key.Seed) {
			t.Errorf("a rendered %T other than the gateway references the capability-signing Secret or holds its seed", list)
		}
	}
}

// A Secret holding a second public key, written here by hand as a later
// release's rotation will write it, puts both keys in the verifier's list,
// at most two and in the rotation's order. Nothing in this release writes
// those slots.
func TestTheVerifierListsTheSecondKeyTheSecretHolds(t *testing.T) {
	withDispatcher(t)
	r, cl, agent := taskSigningTestReconciler(t)
	ctx := context.Background()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	for i := 0; i < 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	letTheGatewayThrough(t, ctx, cl, r, req, agent)

	key := types.NamespacedName{Name: a2aCapSigningKeyName(agent), Namespace: agent.Namespace}
	secret := &corev1.Secret{}
	if err := cl.Get(ctx, key, secret); err != nil {
		t.Fatal(err)
	}
	active, ok := readA2AClusterKey(secret, a2aCapSigningKeySecret)
	if !ok {
		t.Fatal("the Secret does not read back")
	}
	pub := func() string {
		kp, err := nkeys.CreateCluster()
		if err != nil {
			t.Fatal(err)
		}
		p, err := kp.PublicKey()
		if err != nil {
			t.Fatal(err)
		}
		return p
	}
	previous, next := pub(), pub()
	user, err := nkeys.CreateUser()
	if err != nil {
		t.Fatal(err)
	}
	userPub, err := user.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	verifierList := func() string {
		t.Helper()
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatal(err)
		}
		dep := &appsv1.Deployment{}
		if err := cl.Get(ctx, types.NamespacedName{Name: a2aVerifierName(agent), Namespace: agent.Namespace}, dep); err != nil {
			t.Fatal(err)
		}
		var list string
		for _, c := range dep.Spec.Template.Spec.Containers {
			for _, e := range c.Env {
				if c.Name == a2aVerifierContainerName && e.Name == a2aCapSigningKeysEnvVar {
					list = e.Value
				}
			}
		}
		return list
	}
	write := func(data map[string]string) {
		t.Helper()
		if err := cl.Get(ctx, key, secret); err != nil {
			t.Fatal(err)
		}
		delete(secret.Data, a2aCapSigningPreviousPubKey)
		delete(secret.Data, a2aCapSigningNextPubKey)
		for k, v := range data {
			secret.Data[k] = []byte(v)
		}
		if err := cl.Update(ctx, secret); err != nil {
			t.Fatal(err)
		}
	}

	for _, tc := range []struct {
		name string
		data map[string]string
		want string
	}{
		{"a staged key", map[string]string{a2aCapSigningNextPubKey: next}, active.Public + "," + next},
		{"a key being retired", map[string]string{a2aCapSigningPreviousPubKey: previous}, previous + "," + active.Public},
		{"both slots, which nothing writes", map[string]string{a2aCapSigningPreviousPubKey: previous, a2aCapSigningNextPubKey: next}, previous + "," + active.Public},
		{"a slot that is not a public cluster key", map[string]string{a2aCapSigningNextPubKey: "not-a-key"}, active.Public},
		{"a previous slot that is not a public cluster key", map[string]string{a2aCapSigningPreviousPubKey: "not-a-key"}, active.Public},
		{"a slot holding a user key, which the verifier refuses", map[string]string{a2aCapSigningPreviousPubKey: userPub, a2aCapSigningNextPubKey: userPub}, active.Public},
		{"a slot repeating the active key", map[string]string{a2aCapSigningPreviousPubKey: active.Public}, active.Public},
		{"a next slot repeating the active key", map[string]string{a2aCapSigningNextPubKey: active.Public}, active.Public},
		{"no second key", nil, active.Public},
	} {
		write(tc.data)
		if got := verifierList(); got != tc.want {
			t.Errorf("%s: the verifier's list (%d key(s)) is not the one wanted (%d key(s), previous, active, next)", tc.name, strings.Count(got, ",")+1, strings.Count(tc.want, ",")+1)
		}
		if rv, k := secret.ResourceVersion, mustGetSecret(t, ctx, cl, key); k.ResourceVersion != rv {
			t.Errorf("%s: the reconcile rewrote the Secret; this release must leave the slots as it finds them", tc.name)
		}
	}
}

func mustGetSecret(t *testing.T, ctx context.Context, cl client.Client, key types.NamespacedName) *corev1.Secret {
	t.Helper()
	s := &corev1.Secret{}
	if err := cl.Get(ctx, key, s); err != nil {
		t.Fatal(err)
	}
	return s
}
