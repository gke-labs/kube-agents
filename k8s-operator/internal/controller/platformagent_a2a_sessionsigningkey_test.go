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
	"strings"
	"testing"

	"github.com/nats-io/nkeys"
	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The session-signing key (#5624, Track 7): generated once beside the
// task-signing key, a different keypair, its seed mounted by the A2A gateway
// alone, and its public half in the broker's environment beside the session
// audience.

func TestTheSessionSigningKeyIsGeneratedOnceAndKeptApartFromTheTaskKey(t *testing.T) {
	r, cl, agent := taskSigningTestReconciler(t)
	ctx := context.Background()

	first, err := r.ensureA2ASessionSigningKeySecret(ctx, agent)
	if err != nil {
		t.Fatalf("ensure: %v", err)
	}
	if !nkeys.IsValidPublicClusterKey(first.Public) || !strings.HasPrefix(first.Seed, "SC") {
		t.Errorf("the key is not a cluster key: public %q", first.Public)
	}
	again, err := r.ensureA2ASessionSigningKeySecret(ctx, agent)
	if err != nil || *again != *first {
		t.Fatalf("the key changed on a second reconcile (%v); a new key refuses every credential already handed out", err)
	}
	task, err := r.ensureA2ATaskSigningKeySecret(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	if task.Public == first.Public {
		t.Fatal("the session-signing key is the task-signing key")
	}

	secret := &corev1.Secret{}
	if err := cl.Get(ctx, types.NamespacedName{Name: "test-agent-a2a-session-signing-key", Namespace: "test-ns"}, secret); err != nil {
		t.Fatalf("the session-signing Secret was not created: %v", err)
	}
	if !metav1.IsControlledBy(secret, agent) {
		t.Error("the session-signing Secret is not owned by the PlatformAgent, so nothing reclaims it")
	}
	if string(secret.Data[a2aSessionSigningSeedKey]) != first.Seed || len(secret.Data) != 2 {
		t.Errorf("the Secret's data %v is not the seed and its public half", secretDataKeys(secret.Data))
	}

	// Rotation: delete the Secret and the next pass makes a new key.
	if err := cl.Delete(ctx, secret); err != nil {
		t.Fatal(err)
	}
	rotated, err := r.ensureA2ASessionSigningKeySecret(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	if rotated.Public == first.Public {
		t.Error("a deleted Secret came back with the same key")
	}
}

func TestAnUnownedSessionSigningSecretIsRefused(t *testing.T) {
	r, cl, agent := taskSigningTestReconciler(t)
	ctx := context.Background()
	_, data, err := generateA2AClusterKey(a2aSessionSigningKeySecret)
	if err != nil {
		t.Fatal(err)
	}
	planted := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "test-agent-a2a-session-signing-key", Namespace: "test-ns"}, Data: data}
	if err := cl.Create(ctx, planted); err != nil {
		t.Fatal(err)
	}
	if _, err := r.ensureA2ASessionSigningKeySecret(ctx, agent); err == nil || !strings.Contains(err.Error(), "refusing to adopt unowned Secret test-ns/test-agent-a2a-session-signing-key as the A2A session-signing key") {
		t.Fatalf("ensure err = %v; want the unowned-Secret refusal", err)
	}
}

// After a full reconcile the gateway Deployment is the one object that
// references the session-signing Secret: a volume of the seed alone,
// defaultMode 0400 (0440 on the node, once the pod's FSGroup adds group read),
// mounted read-only by the gateway container, readable through that FSGroup,
// with the path in its env. Nothing else names the Secret or
// carries the seed.
func TestOnlyTheGatewayHoldsTheSessionSigningSeed(t *testing.T) {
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
	secretName := a2aSessionSigningKeyName(agent)
	secret := &corev1.Secret{}
	if err := cl.Get(ctx, types.NamespacedName{Name: secretName, Namespace: agent.Namespace}, secret); err != nil {
		t.Fatalf("the session-signing Secret: %v", err)
	}
	key, ok := readA2AClusterKey(secret, a2aSessionSigningKeySecret)
	if !ok {
		t.Fatal("the session-signing Secret does not read back")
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
		if len(v.Secret.Items) != 1 || v.Secret.Items[0].Key != a2aSessionSigningSeedKey || v.Secret.DefaultMode == nil || *v.Secret.DefaultMode != 0o400 {
			t.Errorf("the gateway's seed volume %+v, want the seed key alone at defaultMode 0400", v.Secret)
		}
	}
	if seedVolumes != 1 {
		t.Errorf("the gateway has %d volumes of the session-signing Secret, want 1", seedVolumes)
	}
	if sc := spec.SecurityContext; sc == nil || sc.FSGroup == nil || sc.RunAsUser == nil || *sc.FSGroup != *sc.RunAsUser {
		t.Errorf("the gateway pod's security context %+v: without FSGroup set to its user's group, the seed is unreadable to it", sc)
	}
	var mounted bool
	for _, c := range append(append([]corev1.Container{}, spec.InitContainers...), spec.Containers...) {
		for _, m := range c.VolumeMounts {
			if m.Name != a2aSessionSigningSeedVolume {
				continue
			}
			if c.Name != a2aGatewayContainerName || !m.ReadOnly {
				t.Errorf("container %s mounts the seed (readOnly=%v); only the gateway container may, read-only", c.Name, m.ReadOnly)
			}
			mounted = true
		}
		for _, e := range c.Env {
			if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil && e.ValueFrom.SecretKeyRef.Name == secretName {
				t.Errorf("container %s takes the session-signing Secret as env %s; the seed is a file", c.Name, e.Name)
			}
			if e.Name == a2aSessionSigningSeedFileEnvVar && (c.Name != a2aGatewayContainerName || e.Value != a2aSessionSigningSeedMountPath+"/"+a2aSessionSigningSeedFile) {
				t.Errorf("container %s has %s=%q", c.Name, e.Name, e.Value)
			}
		}
	}
	if !mounted {
		t.Error("the gateway container does not mount the seed")
	}
	// The ceiling the broker holds a session credential to rides beside the
	// seed, so the gateway never mints one the broker refuses.
	var ceiling bool
	for _, c := range spec.Containers {
		if c.Name != a2aGatewayContainerName {
			continue
		}
		for _, e := range c.Env {
			if e.Name == credentialProxyTaskCredentialMaxLifetimeEnvVar {
				ceiling = e.Value == a2aTaskCredentialMaxLifetimeEnv(agent).Value
			}
		}
	}
	if !ceiling {
		t.Errorf("the gateway container has no %s, or another value than the broker's", credentialProxyTaskCredentialMaxLifetimeEnvVar)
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
						t.Errorf("Secret %s key %s carries the session-signing seed or names its Secret", s.Name, k)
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
			t.Errorf("a rendered %T other than the gateway references the session-signing Secret or holds its seed", list)
		}
	}
}

// The broker trusts the session-signing public half, as a plain value, beside
// the session audience and only there; kube-proxy, which has no session gate,
// never gets it.
func TestTheSessionSigningPublicKeyReachesTheBrokerWithTheSessionRole(t *testing.T) {
	for _, view := range []string{"true", "false"} {
		t.Run("session view "+view, func(t *testing.T) {
			t.Setenv(a2aSessionClusterViewEnvVar, view)
			r, cl, agent := taskSigningTestReconciler(t)
			ctx := context.Background()
			req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
			for i := 0; i < 2; i++ {
				if _, err := r.Reconcile(ctx, req); err != nil {
					t.Fatalf("Reconcile %d: %v", i+1, err)
				}
			}
			key, err := r.ensureA2ASessionSigningKeySecret(ctx, agent)
			if err != nil {
				t.Fatal(err)
			}
			broker := &appsv1.Deployment{}
			if err := cl.Get(ctx, types.NamespacedName{Name: credentialProxyName(agent), Namespace: agent.Namespace}, broker); err != nil {
				t.Fatalf("broker Deployment: %v", err)
			}
			var env []corev1.EnvVar
			for _, c := range broker.Spec.Template.Spec.Containers {
				env = append(env, c.Env...)
			}
			value, count := envValueCount(env, credentialProxySessionSigningKeysEnvVar)
			_, audiences := envValueCount(env, "CREDENTIAL_PROXY_SESSION_AUDIENCE")
			lifetime, lifetimes := envValueCount(env, credentialProxyTaskCredentialMaxLifetimeEnvVar)
			if view == "true" {
				if count != 1 || value != key.Public || audiences != 1 {
					t.Errorf("%s = %q (x%d) beside %d session audiences, want the plain public key %q once", credentialProxySessionSigningKeysEnvVar, value, count, audiences, key.Public)
				}
				// The session gate's lifetime ceiling is rendered even with no
				// profile caller, and once.
				if want := a2aTaskCredentialMaxLifetimeEnv(agent).Value; lifetimes != 1 || lifetime != want {
					t.Errorf("%s = %q (x%d), want the task-credential ceiling %q once", credentialProxyTaskCredentialMaxLifetimeEnvVar, lifetime, lifetimes, want)
				}
			} else if count != 0 || audiences != 0 {
				t.Errorf("with no session view the broker has %s x%d and the session audience x%d", credentialProxySessionSigningKeysEnvVar, count, audiences)
			}
			for _, c := range broker.Spec.Template.Spec.Containers {
				for _, e := range c.Env {
					if e.ValueFrom != nil && e.ValueFrom.SecretKeyRef != nil && e.ValueFrom.SecretKeyRef.Name == a2aSessionSigningKeyName(agent) {
						t.Errorf("broker container %s references the session-signing Secret", c.Name)
					}
				}
			}
			kubeProxy := &appsv1.Deployment{}
			if err := cl.Get(ctx, types.NamespacedName{Name: kubeProxyName(agent), Namespace: agent.Namespace}, kubeProxy); err == nil {
				raw, _ := json.Marshal(kubeProxy)
				if strings.Contains(string(raw), credentialProxySessionSigningKeysEnvVar) || strings.Contains(string(raw), key.Public) {
					t.Error("kube-proxy carries the session-signing public key")
				}
			}
		})
	}
}

// The session gate's lifetime ceiling is the install's maxTaskDeadlineSeconds,
// rendered once on the broker: by the profile env when a bound AgentProfile
// gives the broker a profile role, and by the session env without one. A
// lowered value, compared as a literal, so a hard-coded default fails too.
func TestTheSessionGateCeilingIsTheInstallsLoweredValueOnce(t *testing.T) {
	t.Setenv(a2aSessionClusterViewEnvVar, "true")
	const lowered, want = 1800, "30m0s"
	for _, withProfile := range []bool{true, false} {
		name := "no profile"
		if withProfile {
			name = "a bound profile"
		}
		t.Run(name, func(t *testing.T) {
			scheme := setupScheme()
			agent := a2aTestAgent()
			agent.UID = "agent-uid"
			agent.Spec.Harness = &agentv1alpha1.HarnessSpec{Tuning: &agentv1alpha1.TuningSpec{
				Profiles: &agentv1alpha1.ProfileTuning{MaxTaskDeadlineSeconds: ptr.To(lowered)},
			}}
			objects := []client.Object{agent}
			if withProfile {
				profile := testAgentProfile(agent.Namespace, "auditor")
				objects = append(objects, &profile, profileNamespaceObject(agent))
			}
			cl := fake.NewClientBuilder().
				WithScheme(scheme).
				WithObjects(objects...).
				WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
				WithInterceptorFuncs(fakeServerSideApplyInterceptors()).
				Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
			ctx := context.Background()
			req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
			for i := 0; i < 2; i++ {
				if _, err := r.Reconcile(ctx, req); err != nil {
					t.Fatalf("Reconcile %d: %v", i+1, err)
				}
			}
			broker := &appsv1.Deployment{}
			if err := cl.Get(ctx, types.NamespacedName{Name: credentialProxyName(agent), Namespace: agent.Namespace}, broker); err != nil {
				t.Fatalf("broker Deployment: %v", err)
			}
			var env []corev1.EnvVar
			for _, c := range broker.Spec.Template.Spec.Containers {
				env = append(env, c.Env...)
			}
			// The case is the one it names: the session key is rendered, and
			// the profile role is or isn't.
			if _, keys := envValueCount(env, credentialProxySessionSigningKeysEnvVar); keys != 1 {
				t.Fatalf("%s x%d, want the session view's key once", credentialProxySessionSigningKeysEnvVar, keys)
			}
			if _, identities := envValueCount(env, credentialProxyProfileIdentitiesFileEnvVar); (identities == 1) != withProfile {
				t.Fatalf("%s x%d with a profile %v", credentialProxyProfileIdentitiesFileEnvVar, identities, withProfile)
			}
			if value, count := envValueCount(env, credentialProxyTaskCredentialMaxLifetimeEnvVar); count != 1 || value != want {
				t.Errorf("%s = %q (x%d), want the lowered ceiling %q once", credentialProxyTaskCredentialMaxLifetimeEnvVar, value, count, want)
			}
		})
	}
}

// A CR's spec.deployment.env can't choose the session keys a broker-side
// container trusts, or hand one a seed file.
func TestTheSessionSigningEnvIsReserved(t *testing.T) {
	merged := mergeCredentialProxyEnv(nil, []corev1.EnvVar{
		{Name: credentialProxySessionSigningKeysEnvVar, Value: "Ctheirs"},
		{Name: a2aSessionSigningSeedFileEnvVar, Value: "/tmp/theirs"},
		{Name: "HARMLESS_PLUGIN_SETTING", Value: "kept"},
	})
	for _, name := range []string{credentialProxySessionSigningKeysEnvVar, a2aSessionSigningSeedFileEnvVar} {
		if _, count := envValueCount(merged, name); count != 0 {
			t.Errorf("%s survived the merge from spec.deployment.env", name)
		}
	}
	if value, count := envValueCount(merged, "HARMLESS_PLUGIN_SETTING"); count != 1 || value != "kept" {
		t.Error("the merge dropped an unrelated variable; the reserved list is too wide")
	}
}

func secretDataKeys(m map[string][]byte) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	return out
}

// A CR's spec.deployment.env can't choose the bus TLS server name or the bus
// token file that the broker's revocation process reads.
func TestTheRevocationProcessBusEnvIsReserved(t *testing.T) {
	merged := mergeCredentialProxyEnv(nil, []corev1.EnvVar{
		{Name: a2aNATSTLSServerNameEnv, Value: "theirs.example"},
		{Name: a2aBusTokenFileEnv, Value: "/tmp/theirs"},
		{Name: "NATS_URL", Value: "nats://theirs:4222"},
		{Name: a2aNATSCAFileEnv, Value: "/tmp/theirs-ca"},
		{Name: "HARMLESS_PLUGIN_SETTING", Value: "kept"},
	})
	for _, name := range []string{a2aNATSTLSServerNameEnv, a2aBusTokenFileEnv, "NATS_URL", a2aNATSCAFileEnv} {
		if _, count := envValueCount(merged, name); count != 0 {
			t.Errorf("%s survived the merge from spec.deployment.env", name)
		}
	}
	if value, count := envValueCount(merged, "HARMLESS_PLUGIN_SETTING"); count != 1 || value != "kept" {
		t.Error("the merge dropped an unrelated variable; the reserved list is too wide")
	}
}
