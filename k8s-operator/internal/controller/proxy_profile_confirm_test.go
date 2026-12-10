// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package controller

import (
	"context"
	"errors"
	"reflect"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// confirmTestPod is a running kube-proxy replica created at created.
func confirmTestPod(agent *agentv1alpha1.PlatformAgent, name string, created time.Time) *corev1.Pod {
	return &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name: name, Namespace: agent.Namespace, Labels: kubeProxySelector(agent),
			CreationTimestamp: metav1.NewTime(created),
		},
		Status: corev1.PodStatus{Phase: corev1.PodRunning, PodIP: "10.0.0.1"},
	}
}

// answers is a scripted reader: each pod's successive answers, the last one
// repeating.
type answers map[string][]func() (proxyGenerationReading, error)

func (a answers) reader(t *testing.T) proxyGenerationReader {
	calls := map[string]int{}
	return func(_ context.Context, pod *corev1.Pod, port int32, family string) (proxyGenerationReading, error) {
		if port != kubeProxyMetricsPort || family != kubeProxyProfileGateInfoMetric {
			t.Errorf("read %s on %d for %s, want kube-proxy's metrics port and gauge", pod.Name, port, family)
		}
		script := a[pod.Name]
		if len(script) == 0 {
			t.Fatalf("no answer for %s", pod.Name)
		}
		i := min(calls[pod.Name], len(script)-1)
		calls[pod.Name]++
		return script[i]()
	}
}

func on(gen string) func() (proxyGenerationReading, error) {
	return func() (proxyGenerationReading, error) {
		return proxyGenerationReading{Reports: true, Generation: gen}, nil
	}
}

func noGauge() (proxyGenerationReading, error) { return proxyGenerationReading{}, nil }

func unreachable() (proxyGenerationReading, error) {
	return proxyGenerationReading{}, errors.New("dial tcp 10.0.0.1:8444: i/o timeout")
}

func TestConfirmProxyProfileMap(t *testing.T) {
	const want, old = "want", "old"
	written := time.Date(2026, 12, 10, 12, 0, 0, 0, time.UTC)
	before, after := written.Add(-time.Hour), written.Add(time.Minute)
	for name, tc := range map[string]struct {
		pods      map[string]time.Time
		script    answers
		confirmed bool
		fallback  string
		pending   []string
	}{
		"every replica on the map": {
			pods:      map[string]time.Time{"kp-a": before, "kp-b": before},
			script:    answers{"kp-a": {on(want)}, "kp-b": {on(want)}},
			confirmed: true,
		},
		"a replica on an older map holds it up": {
			pods:    map[string]time.Time{"kp-a": before, "kp-b": before},
			script:  answers{"kp-a": {on(want)}, "kp-b": {on(old)}},
			pending: []string{"kp-b"},
		},
		"a replica that has loaded nothing yet holds it up": {
			pods:    map[string]time.Time{"kp-a": before},
			script:  answers{"kp-a": {on("")}},
			pending: []string{"kp-a"},
		},
		// The mixed-version set: two replicas on an image that reports, one
		// on an older image that doesn't. The proxy can't confirm and falls
		// back, naming the old replica; the bind never waits on a gauge that
		// will not come.
		"a mixed-version set falls back": {
			pods:     map[string]time.Time{"kp-a": before, "kp-b": before, "kp-old": before},
			script:   answers{"kp-a": {on(want)}, "kp-b": {on(want)}, "kp-old": {noGauge}},
			fallback: "kp-old",
		},
		// kube-proxy deletes the old series before setting the new one; a
		// read between the two sees no gauge once.
		"a replica caught between series is read again": {
			pods:      map[string]time.Time{"kp-a": before},
			script:    answers{"kp-a": {noGauge, on(want)}},
			confirmed: true,
		},
		"an unreadable replica from before the write holds it up": {
			pods:    map[string]time.Time{"kp-a": before},
			script:  answers{"kp-a": {unreachable}},
			pending: []string{"kp-a"},
		},
		"an unreadable replica started after the write mounted the map": {
			pods:      map[string]time.Time{"kp-a": after},
			script:    answers{"kp-a": {unreachable}},
			confirmed: true,
		},
		"no replica running confirms nothing is out of date": {
			pods:      map[string]time.Time{},
			confirmed: true,
		},
	} {
		t.Run(name, func(t *testing.T) {
			agent := a2aTestAgent()
			objs := []client.Object{agent}
			for pod, created := range tc.pods {
				objs = append(objs, confirmTestPod(agent, pod, created))
			}
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), proxyGeneration: tc.script.reader(t)}
			target := proxyProfileTargets(agent)[0]
			got, err := r.confirmProxyProfileMap(context.Background(), agent, target, want, written, true)
			if err != nil {
				t.Fatal(err)
			}
			var pending []string
			for _, p := range got.Pending {
				pending = append(pending, p.Pod)
			}
			if got.Confirmed != tc.confirmed || got.Fallback != tc.fallback || !sameSet(pending, tc.pending) {
				t.Errorf("got confirmed %v, fallback %q, pending %v; want %v, %q, %v", got.Confirmed, got.Fallback, pending, tc.confirmed, tc.fallback, tc.pending)
			}
		})
	}
}

// Terminating and not-yet-running replicas take no new connections and
// aren't read.
func TestConfirmProxyProfileMapSkipsPodsThatServeNothingNew(t *testing.T) {
	agent := a2aTestAgent()
	terminating := confirmTestPod(agent, "kp-going", time.Now())
	now := metav1.Now()
	terminating.DeletionTimestamp = &now
	terminating.Finalizers = []string{"test/hold"}
	pending := confirmTestPod(agent, "kp-starting", time.Now())
	pending.Status.Phase = corev1.PodPending
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, terminating, pending).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), proxyGeneration: answers{}.reader(t)}
	got, err := r.confirmProxyProfileMap(context.Background(), agent, proxyProfileTargets(agent)[0], "want", time.Now(), true)
	if err != nil || !got.Confirmed {
		t.Errorf("got %+v, %v; want confirmed with nothing read", got, err)
	}
}

// A profile is confirmed while the record's digest matches the current map's:
// unchanged profiles stay, a newly bound one and one whose tier changed wait.
func TestConfirmedProfilesFollowTheRecordedDigests(t *testing.T) {
	old := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{
		{ServiceAccount: "sa-a", Profile: "a", Tier: "read"},
		{ServiceAccount: "sa-b", Profile: "b", Tier: "read"},
	}}
	current := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{
		{ServiceAccount: "sa-a", Profile: "a", Tier: "read"},
		{ServiceAccount: "sa-b", Profile: "b", Tier: "write"},
		{ServiceAccount: "sa-c", Profile: "c", Tier: "read"},
	}}
	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Annotations: map[string]string{
		profileIdentitiesConfirmedAnnotation: encodeProfileIdentityDigests(profileIdentityDigests(old)),
	}}}
	if got, want := confirmedProfiles(secret, current), map[string]bool{"a": true}; !reflect.DeepEqual(got, want) {
		t.Errorf("confirmed %v, want %v", got, want)
	}
	if got := confirmedProfiles(&corev1.Secret{}, current); len(got) != 0 {
		t.Errorf("no record confirmed %v, want none", got)
	}
	if got := decodeProfileIdentityDigests(encodeProfileIdentityDigests(profileIdentityDigests(current))); !reflect.DeepEqual(got, profileIdentityDigests(current)) {
		t.Errorf("the record does not round-trip: %v", got)
	}
}

func sameSet(a, b []string) bool {
	m := map[string]int{}
	for _, s := range a {
		m[s]++
	}
	for _, s := range b {
		m[s]--
	}
	for _, n := range m {
		if n != 0 {
			return false
		}
	}
	return true
}
