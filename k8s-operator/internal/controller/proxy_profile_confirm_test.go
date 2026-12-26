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
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	policyv1 "k8s.io/api/policy/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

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

// Terminating, failed and not-yet-started replicas aren't read. One not yet
// started holds confirmation up only if it was created by the write: it may
// have mounted the older map. With no replica running at all, but one
// terminating or starting (the broker's Recreate roll), nothing is confirmed:
// no replica holds any map yet.
func TestConfirmProxyProfileMapSkipsPodsThatServeNothingNew(t *testing.T) {
	written := time.Date(2026, 12, 10, 12, 0, 0, 0, time.UTC)
	agent := a2aTestAgent()
	terminating := confirmTestPod(agent, "kp-going", written.Add(-time.Hour))
	gone := metav1.NewTime(written)
	terminating.DeletionTimestamp = &gone
	terminating.Finalizers = []string{"test/hold"}
	evicted := confirmTestPod(agent, "kp-evicted", written.Add(-time.Hour))
	evicted.Status.Phase = corev1.PodFailed
	starting := confirmTestPod(agent, "kp-starting", written.Add(time.Second))
	starting.Status.Phase = corev1.PodPending
	serving := confirmTestPod(agent, "kp-serving", written.Add(-time.Hour))
	confirm := func(t *testing.T, pods ...client.Object) proxyProfileConfirmation {
		t.Helper()
		cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(append([]client.Object{agent}, pods...)...).Build()
		r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), proxyGeneration: answers{"kp-serving": {on("want")}}.reader(t)}
		got, err := r.confirmProxyProfileMap(context.Background(), agent, proxyProfileTargets(agent)[0], "want", written, true)
		if err != nil {
			t.Fatal(err)
		}
		return got
	}
	if got := confirm(t, terminating, evicted, starting, serving); !got.Confirmed || !got.allReported {
		t.Errorf("one replica on the map beside the others: got %+v; want confirmed, every running replica reporting", got)
	}
	if got := confirm(t, terminating, evicted, starting); got.Confirmed || len(got.Pending) != 1 || got.Pending[0].Seen != "no replica running yet" {
		t.Errorf("no replica running, one terminating and one starting: got %+v; want one pending, no replica running yet", got)
	}
	if got := confirm(t, evicted); !got.Confirmed {
		t.Errorf("only a failed pod: got %+v; want confirmed, nothing out of date", got)
	}
	if got := confirm(t); !got.Confirmed {
		t.Errorf("no pod at all: got %+v; want confirmed, nothing out of date", got)
	}

	stale := confirmTestPod(agent, "kp-stale", written)
	stale.Status.Phase = corev1.PodPending
	if got := confirm(t, stale); got.Confirmed || len(got.Pending) != 1 || got.Pending[0].Pod != "kp-stale" {
		t.Errorf("a pod not yet started from before the write: got %+v; want it pending", got)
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

// confirmTestDeployment is kube-proxy's Deployment pinned to pin, with ready
// of replicas on its current template.
func confirmTestDeployment(agent *agentv1alpha1.PlatformAgent, pin string, replicas, updated int32) *appsv1.Deployment {
	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: kubeProxyName(agent), Namespace: agent.Namespace, Generation: 2},
		Spec: appsv1.DeploymentSpec{
			Replicas: &replicas,
			Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{Containers: []corev1.Container{{
				Name: "kube-proxy",
				Env:  []corev1.EnvVar{{Name: credentialProxyProfileIdentitiesSHA256EnvVar, Value: pin}},
			}}}},
		},
		Status: appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: replicas, UpdatedReplicas: updated, AvailableReplicas: replicas},
	}
}

// terminatingPod marks pod terminating since at.
func terminatingPod(pod *corev1.Pod, at time.Time) *corev1.Pod {
	gone := metav1.NewTime(at)
	pod.DeletionTimestamp = &gone
	pod.Finalizers = []string{"test/hold"}
	return pod
}

// pendingPod marks pod not yet running.
func pendingPod(pod *corev1.Pod) *corev1.Pod {
	pod.Status.Phase = corev1.PodPending
	return pod
}

// readySince marks pod Ready since at.
func readySince(pod *corev1.Pod, at time.Time) *corev1.Pod {
	pod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue, LastTransitionTime: metav1.NewTime(at)}}
	return pod
}

// The planner's three conditions for a proxy's answer: a replica that can't
// report never deadlocks (the rollout decides), a replica that never confirms
// holds nothing past the bound (it is restarted, or, unreadable, the rollout
// decides), and within the bound a replica on another map holds the route.
func TestProxyProfileMapHolds(t *testing.T) {
	const want, old = "want", "old"
	written := time.Date(2026, 12, 10, 12, 0, 0, 0, time.UTC)
	before := written.Add(-time.Hour)
	within, past := written.Add(time.Minute), written.Add(proxyProfileMapBound)
	type rollout struct {
		pin     string
		updated int32
	}
	for name, tc := range map[string]struct {
		script     answers
		other      *corev1.Pod // a second replica, on the map
		created    time.Time   // kp-a's creation, before the write unless set
		pinned     bool        // the proxy is in rollout fallback
		operatorNS string
		rollout    *rollout
		now        time.Time
		holds      bool
		fallback   bool
		restart    string
		waiting    bool
	}{
		"confirmed by every replica": {
			script: answers{"kp-a": {on(want)}}, operatorNS: "op", now: within, holds: true,
		},
		"a replica on the old map, within the bound": {
			script: answers{"kp-a": {on(old)}}, operatorNS: "op", now: within,
		},
		"a replica on the old map, past the bound, is restarted": {
			script: answers{"kp-a": {on(old)}}, operatorNS: "op", now: past, restart: "kp-a",
			rollout: &rollout{"", 1},
		},
		"past the bound, beside a replica Ready for long enough: restarted": {
			script: answers{"kp-a": {on(old)}, "kp-b": {on(want)}}, operatorNS: "op", now: past, restart: "kp-a",
			other: readySince(confirmTestPod(a2aTestAgent(), "kp-b", before), before), rollout: &rollout{"", 1},
		},
		"past the bound, beside a replica just Ready: waits": {
			script: answers{"kp-a": {on(old)}, "kp-b": {on(want)}}, operatorNS: "op", now: past, waiting: true,
			other: readySince(confirmTestPod(a2aTestAgent(), "kp-b", before), past.Add(-time.Second)), rollout: &rollout{"", 1},
		},
		"past the bound, beside a replica terminating: waits": {
			script: answers{"kp-a": {on(old)}}, operatorNS: "op", now: past, waiting: true,
			other: terminatingPod(readySince(confirmTestPod(a2aTestAgent(), "kp-b", before), before), past), rollout: &rollout{"", 1},
		},
		"past the bound, beside a replacement not yet running: waits": {
			script: answers{"kp-a": {on(old)}}, operatorNS: "op", now: past, waiting: true,
			other: pendingPod(confirmTestPod(a2aTestAgent(), "kp-b", past.Add(-time.Second))), rollout: &rollout{"", 1},
		},
		"past the bound, while the Deployment rolls: waits": {
			script: answers{"kp-a": {on(old)}}, operatorNS: "op", now: past, waiting: true,
			rollout: &rollout{"", 0},
		},
		"past the bound, no Deployment: waits": {
			script: answers{"kp-a": {on(old)}}, operatorNS: "op", now: past, waiting: true,
		},
		"past the bound, in rollout fallback: the rollout decides, no restart": {
			script: answers{"kp-a": {on(old)}}, operatorNS: "op", now: past, pinned: true,
			rollout: &rollout{want, 0}, fallback: true,
		},
		"past its own bound, a replica started after the write: no restart": {
			script: answers{"kp-a": {on(old)}}, operatorNS: "op", now: past.Add(2 * time.Minute), created: written.Add(time.Minute),
			rollout: &rollout{"", 1}, fallback: true,
		},
		"an unreadable replica, within the bound": {
			script: answers{"kp-a": {unreachable}}, operatorNS: "op", now: within,
		},
		"an unreadable replica, past the bound, rolled out on the map": {
			script: answers{"kp-a": {unreachable}}, operatorNS: "op", now: past,
			rollout: &rollout{want, 1}, holds: true, fallback: true,
		},
		"an unreadable replica, past the bound, still rolling": {
			script: answers{"kp-a": {unreachable}}, operatorNS: "op", now: past,
			rollout: &rollout{want, 0}, fallback: true,
		},
		"an older image, rolled out on the map": {
			script: answers{"kp-a": {noGauge}}, operatorNS: "op", now: within,
			rollout: &rollout{want, 1}, holds: true, fallback: true,
		},
		"an older image, its template pinned to another map": {
			script: answers{"kp-a": {noGauge}}, operatorNS: "op", now: within,
			rollout: &rollout{old, 1}, fallback: true,
		},
		"an older image, its template not pinned yet": {
			script: answers{"kp-a": {noGauge}}, operatorNS: "op", now: within,
			rollout: &rollout{"", 1}, fallback: true,
		},
		"no operator peer: nothing is read, the rollout decides": {
			script: answers{}, now: within,
			rollout: &rollout{want, 1}, holds: true, fallback: true,
		},
	} {
		t.Run(name, func(t *testing.T) {
			agent := a2aTestAgent()
			created := before
			if !tc.created.IsZero() {
				created = tc.created
			}
			objs := []client.Object{agent, confirmTestPod(agent, "kp-a", created)}
			if tc.other != nil {
				objs = append(objs, tc.other)
			}
			if tc.rollout != nil {
				objs = append(objs, confirmTestDeployment(agent, tc.rollout.pin, 1, tc.rollout.updated))
			}
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), OperatorNamespace: tc.operatorNS, proxyGeneration: tc.script.reader(t)}
			got, err := r.proxyProfileMapHolds(context.Background(), agent, proxyProfileTargets(agent)[0], want, written, true, tc.pinned, tc.now)
			if err != nil {
				t.Fatal(err)
			}
			restart := ""
			if got.restart != nil {
				restart = got.restart.Pod
			}
			if got.holds != tc.holds || (got.fallback != "") != tc.fallback || restart != tc.restart || (got.waiting != "") != tc.waiting {
				t.Errorf("got holds %v, fallback %q, restart %q, waiting %q; want holds %v, fallback %v, restart %q, waiting %v",
					got.holds, got.fallback, restart, got.waiting, tc.holds, tc.fallback, tc.restart, tc.waiting)
			}
		})
	}
}

// The broker's Recreate roll, long after the write: the old pod terminating,
// the new one created and not running yet. No replica runs, so nothing is
// confirmed, and nothing is restarted or rolled either: the proxy waits for
// its new pod, rather than falling back and rolling again.
func TestARecreateGapWaitsWithoutFallingBack(t *testing.T) {
	agent := a2aTestAgent()
	written := time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC)
	now := written.Add(9 * 24 * time.Hour)
	old := terminatingPod(confirmTestPod(agent, "kp-a-old", written.Add(-time.Hour)), now.Add(-time.Second))
	replacement := pendingPod(confirmTestPod(agent, "kp-b-new", now.Add(-time.Second)))
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, old, replacement, confirmTestDeployment(agent, "", 1, 0)).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), OperatorNamespace: "op", proxyGeneration: answers{}.reader(t)}
	for _, known := range []bool{true, false} {
		got, err := r.proxyProfileMapHolds(context.Background(), agent, proxyProfileTargets(agent)[0], "want", written, known, false, now)
		if err != nil || got.holds || got.fallback != "" || got.restart != nil {
			t.Errorf("write time known %v: got holds %v, fallback %q, restart %v, %v; want it to wait, neither falling back nor restarting", known, got.holds, got.fallback, got.restart, err)
		}
	}
}

// With no write time on record (a Secret an older operator wrote) the bound
// runs from each replica's own creation: one long running on another map is
// restarted at once, one long unreadable hands the answer to the rollout,
// and one just created is waited for, so none holds forever.
func TestProxyProfileMapHoldsWithoutAWriteTime(t *testing.T) {
	agent := a2aTestAgent()
	now := time.Date(2026, 12, 10, 12, 0, 0, 0, time.UTC)
	for name, tc := range map[string]struct {
		created  time.Time
		answer   func() (proxyGenerationReading, error)
		restart  bool
		fallback bool
	}{
		"long on another map":      {created: now.Add(-time.Hour), answer: on("old"), restart: true},
		"long unreadable":          {created: now.Add(-time.Hour), answer: unreachable, fallback: true},
		"just created, unreadable": {created: now.Add(-time.Second), answer: unreachable},
	} {
		t.Run(name, func(t *testing.T) {
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, confirmTestPod(agent, "kp-a", tc.created),
				confirmTestDeployment(agent, "want", 1, 1)).Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), OperatorNamespace: "op", proxyGeneration: answers{"kp-a": {tc.answer}}.reader(t)}
			got, err := r.proxyProfileMapHolds(context.Background(), agent, proxyProfileTargets(agent)[0], "want", time.Time{}, false, false, now)
			if err != nil || (got.restart != nil) != tc.restart || (got.fallback != "") != tc.fallback {
				t.Errorf("got %+v, %v; want restart %v, fallback %v", got, err, tc.restart, tc.fallback)
			}
		})
	}
}

// anyPort is the script read on whichever proxy's port and gauge.
func (a answers) anyPort(t *testing.T) proxyGenerationReader {
	calls := map[string]int{}
	return func(_ context.Context, pod *corev1.Pod, _ int32, _ string) (proxyGenerationReading, error) {
		script := a[pod.Name]
		if len(script) == 0 {
			t.Fatalf("read %s, which the case says is never read", pod.Name)
		}
		i := min(calls[pod.Name], len(script)-1)
		calls[pod.Name]++
		return script[i]()
	}
}

// confirmTestBroker is the broker's running replica cp-a, created at created.
func confirmTestBroker(agent *agentv1alpha1.PlatformAgent, created time.Time) *corev1.Pod {
	pod := confirmTestPod(agent, "cp-a", created)
	pod.Labels = credentialProxySelector(agent)
	pod.UID = "cp-a-uid"
	return pod
}

// confirmTestBrokerOwners are the broker's settled Deployment and a
// ReplicaSet that controls broker: the chain a restart checks back to the
// live Deployment before it evicts the pod. With foreign, another Deployment
// controls the ReplicaSet.
func confirmTestBrokerOwners(agent *agentv1alpha1.PlatformAgent, broker *corev1.Pod, foreign bool) (*appsv1.Deployment, *appsv1.ReplicaSet) {
	dep := confirmTestDeployment(agent, "", 1, 1)
	dep.Name = credentialProxyName(agent)
	dep.UID = "cp-deployment-uid"
	owner := metav1.OwnerReference{APIVersion: "apps/v1", Kind: "Deployment", Name: dep.Name, UID: dep.UID, Controller: ptr.To(true)}
	if foreign {
		owner.Name, owner.UID = "another-deployment", "another-deployment-uid"
	}
	rs := &appsv1.ReplicaSet{ObjectMeta: metav1.ObjectMeta{Name: dep.Name + "-abc", Namespace: agent.Namespace, UID: "cp-rs-uid",
		OwnerReferences: []metav1.OwnerReference{owner}}}
	broker.OwnerReferences = []metav1.OwnerReference{{APIVersion: "apps/v1", Kind: "ReplicaSet", Name: rs.Name, UID: rs.UID, Controller: ptr.To(true)}}
	return dep, rs
}

// The pass's verdict over every proxy, the record it stamps, and the
// requeue: the planner's conditions at the level the reconcile sees them.
func TestReconcileProxyProfileMap(t *testing.T) {
	written := time.Date(2026, 12, 10, 12, 0, 0, 0, time.UTC)
	config := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{
		{ServiceAccount: "sa-a", Profile: "a", Tier: "read"},
	}}
	want := profileIdentitiesSHA256(config)
	kubeProxyHolds := kubeProxyProfileState{gate: config, mapHeld: &proxyProfileMapHeld{target: proxyProfileTarget{name: proxyNameKubeProxy, rollout: proxyNameKubeProxy},
		holds: true, confirmation: proxyProfileConfirmation{Proxy: proxyNameKubeProxy, Confirmed: true, allReported: true}}}
	kubeProxyOld := kubeProxyProfileState{gate: config, mapHeld: &proxyProfileMapHeld{target: proxyProfileTarget{name: proxyNameKubeProxy, rollout: proxyNameKubeProxy},
		confirmation: proxyProfileConfirmation{Proxy: proxyNameKubeProxy, Pending: []proxyReplicaPending{{Proxy: proxyNameKubeProxy, Pod: "kp-a", Seen: "old"}}}}}
	for name, tc := range map[string]struct {
		kubeProxy   kubeProxyProfileState
		kubeProxyAt bool // a kube-proxy pod exists (and is never read)
		broker      func() (proxyGenerationReading, error)
		rolledOut   bool
		unowned     bool   // the broker pod has no controller, under a settled Deployment
		owned       bool   // a ReplicaSet of the broker's Deployment controls its pod
		foreignRS   bool   // a ReplicaSet of another Deployment controls its pod
		brokerAfter bool   // the broker pod was created after the write
		was         string // the rollout record before the pass
		now         time.Time
		reason      string
		stamped     bool
		requeue     bool
		rollout     string // the rollout record after the pass
		restarted   bool
		refusal     error  // the API server's answer to the restart's eviction
		message     string // a part of the verdict's message, and of its Event's where it is ReplicaNotConfirmed
	}{
		"every replica on the map": {
			kubeProxy: kubeProxyHolds, broker: on(want), now: written.Add(time.Minute),
			reason: reasonProxyProfileMapAllReplicas, stamped: true,
		},
		"every replica on the map takes both proxies off the rollout record": {
			kubeProxy: kubeProxyHolds, broker: on(want), was: "credential-proxy,kube-proxy", now: written.Add(time.Minute),
			reason: reasonProxyProfileMapAllReplicas, stamped: true,
		},
		"a broker replica on the old map names it": {
			kubeProxy: kubeProxyHolds, broker: on("old"), now: written.Add(time.Minute),
			reason: reasonProxyProfileMapPending, requeue: true,
		},
		"a pending broker keeps its rollout record; a confirmed kube-proxy leaves it": {
			kubeProxy: kubeProxyHolds, broker: on("old"), was: "credential-proxy,kube-proxy", now: written.Add(time.Minute),
			reason: reasonProxyProfileMapPending, requeue: true, rollout: "credential-proxy",
		},
		"a kube-proxy replica on the old map holds it too": {
			kubeProxy: kubeProxyOld, broker: on(want), now: written.Add(time.Minute),
			reason: reasonProxyProfileMapPending, requeue: true,
		},
		"past the bound, a broker replica on the old map is restarted": {
			kubeProxy: kubeProxyHolds, broker: on("old"), owned: true, now: written.Add(proxyProfileMapBound),
			reason: reasonProxyProfileMapNotConfirmed, requeue: true, restarted: true, message: ": restarting it",
		},
		"past the bound, a broker replica whose eviction its PodDisruptionBudget refuses is left for a later pass": {
			kubeProxy: kubeProxyHolds, broker: on("old"), owned: true, now: written.Add(proxyProfileMapBound),
			refusal: apierrors.NewTooManyRequests("Cannot evict pod as it would violate the pod's disruption budget.", 0),
			reason:  reasonProxyProfileMapNotConfirmed, requeue: true,
			message: ": its eviction is refused (Cannot evict pod as it would violate the pod's disruption budget); trying again",
		},
		"past the bound, a broker replica whose eviction RBAC refuses keeps the verdict": {
			kubeProxy: kubeProxyHolds, broker: on("old"), owned: true, now: written.Add(proxyProfileMapBound),
			refusal: apierrors.NewForbidden(corev1.Resource("pods"), "cp-a", errors.New(`cannot create resource "pods/eviction"`)),
			reason:  reasonProxyProfileMapNotConfirmed, requeue: true, message: `: its eviction is refused (pods "cp-a" is forbidden`,
		},
		"past the bound, a broker replica whose eviction runs out of time is left for a later pass": {
			kubeProxy: kubeProxyHolds, broker: on("old"), owned: true, now: written.Add(proxyProfileMapBound),
			refusal: fmt.Errorf("Post \"https://api/v1/namespaces/ns/pods/cp-a/eviction\": %w", context.DeadlineExceeded),
			reason:  reasonProxyProfileMapNotConfirmed, requeue: true, message: ": its eviction did not complete within 15s; trying again",
		},
		"past the bound, a broker pod no ReplicaSet of its Deployment controls is left": {
			kubeProxy: kubeProxyHolds, broker: on("old"), foreignRS: true, now: written.Add(proxyProfileMapBound),
			reason: reasonProxyProfileMapNotConfirmed, requeue: true, message: ": no ReplicaSet of its Deployment controls it, so it is left alone",
		},
		"past the bound, a broker pod with no controller is left": {
			kubeProxy: kubeProxyHolds, broker: on("old"), unowned: true, now: written.Add(proxyProfileMapBound),
			reason: reasonProxyProfileMapNotConfirmed, requeue: true, message: ": no ReplicaSet of its Deployment controls it, so it is left alone",
		},
		"an unreadable broker started after the write holds, but stays on the rollout record": {
			kubeProxy: kubeProxyHolds, broker: unreachable, brokerAfter: true, was: "credential-proxy", now: written.Add(time.Minute),
			reason: reasonProxyProfileMapAllReplicas, stamped: true, rollout: "credential-proxy",
		},
		"past the bound, an unreadable broker falls back, its rollout not pinned yet": {
			kubeProxy: kubeProxyHolds, broker: unreachable, now: written.Add(proxyProfileMapBound),
			reason: reasonProxyProfileMapNotConfirmed, requeue: true, rollout: "credential-proxy",
		},
		"past the bound, an unreadable broker rolled out onto the map": {
			kubeProxy: kubeProxyHolds, broker: unreachable, rolledOut: true, was: "credential-proxy", now: written.Add(proxyProfileMapBound),
			reason: reasonProxyProfileMapFallback, stamped: true, rollout: "credential-proxy",
		},
		"an older broker image, rolled out onto the map": {
			kubeProxy: kubeProxyHolds, broker: noGauge, rolledOut: true, was: "credential-proxy", now: written.Add(time.Minute),
			reason: reasonProxyProfileMapFallback, stamped: true, rollout: "credential-proxy",
		},
		// kube-proxy without the gate serves no profile worker: it isn't read
		// and doesn't count, and its rollout record stays as it was.
		"kube-proxy without the gate doesn't count": {
			kubeProxy: kubeProxyProfileState{}, kubeProxyAt: true, broker: on(want), was: "kube-proxy", now: written.Add(time.Minute),
			reason: reasonProxyProfileMapAllReplicas, stamped: true, rollout: "kube-proxy",
		},
	} {
		t.Run(name, func(t *testing.T) {
			agent := a2aTestAgent()
			brokerCreated := written.Add(-time.Hour)
			if tc.brokerAfter {
				brokerCreated = written.Add(time.Second)
			}
			broker := confirmTestBroker(agent, brokerCreated)
			secret := identitiesSecretFor(agent, config, "")
			if tc.was != "" {
				secret.Annotations = map[string]string{profileIdentitiesRolloutAnnotation: tc.was}
			}
			objs := []client.Object{agent, secret}
			if tc.kubeProxyAt {
				objs = append(objs, confirmTestPod(agent, "kp-a", written.Add(-time.Hour)))
			}
			switch {
			case tc.owned || tc.foreignRS:
				dep, rs := confirmTestBrokerOwners(agent, broker, tc.foreignRS)
				objs = append(objs, dep, rs)
			case tc.rolledOut:
				dep := confirmTestDeployment(agent, want, 1, 1)
				dep.Name = credentialProxyName(agent)
				objs = append(objs, dep)
			case tc.unowned:
				dep := confirmTestDeployment(agent, "", 1, 1)
				dep.Name = credentialProxyName(agent)
				objs = append(objs, dep)
			}
			objs = append(objs, broker)
			var manager client.FieldOwner
			var evictions []string
			var evictedUID string
			deletedDirectly := false
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).
				WithInterceptorFuncs(interceptor.Funcs{Patch: func(ctx context.Context, c client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
					for _, o := range opts {
						if fo, ok := o.(client.FieldOwner); ok {
							manager = fo
						}
					}
					return c.Patch(ctx, obj, patch, opts...)
				}, Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
					// The fake evicts with a Delete that bypasses this hook, so
					// only a direct delete, which skips the budget, lands here.
					deletedDirectly = deletedDirectly || obj.GetName() == broker.Name
					return c.Delete(ctx, obj, opts...)
				}, SubResourceCreate: func(ctx context.Context, c client.Client, sub string, obj, subResource client.Object, opts ...client.SubResourceCreateOption) error {
					evictions = append(evictions, sub)
					// Past the 10s Retry-After of a budget whose status lags its
					// spec, so that client-go's first retry lands.
					if deadline, ok := ctx.Deadline(); !ok || time.Until(deadline) <= 10*time.Second {
						t.Errorf("the eviction call's deadline is %v away (set: %v); want one more than 10s away", time.Until(deadline), ok)
					}
					// Checked step by step: a nil dereference here would panic
					// the package's test binary and name no assertion.
					switch e, ok := subResource.(*policyv1.Eviction); {
					case !ok:
						t.Errorf("the restart sends a %T, want a *policyv1.Eviction", subResource)
					case e.DeleteOptions == nil:
						t.Error("the eviction carries no DeleteOptions")
					case e.DeleteOptions.Preconditions == nil:
						t.Error("the eviction's DeleteOptions carry no Preconditions")
					case e.DeleteOptions.Preconditions.UID == nil:
						t.Error("the eviction's Preconditions carry no UID")
					default:
						evictedUID = string(*e.DeleteOptions.Preconditions.UID)
					}
					if tc.refusal != nil {
						return tc.refusal
					}
					return c.SubResource(sub).Create(ctx, obj, subResource, opts...)
				}}).Build()
			recorder := record.NewFakeRecorder(16)
			r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), OperatorNamespace: "op", Recorder: recorder,
				proxyGeneration:            answers{"cp-a": {tc.broker}}.anyPort(t),
				profileIdentitiesWrittenAt: func(*corev1.Secret) (time.Time, bool) { return written, true }}
			pass, err := r.reconcileProxyProfileMap(context.Background(), agent, credentialProxyProfileRead{config: config}, tc.kubeProxy, tc.now)
			if err != nil {
				t.Fatal(err)
			}
			if pass.verdict == nil || pass.verdict.Reason != tc.reason {
				t.Fatalf("verdict %+v, want reason %s", pass.verdict, tc.reason)
			}
			if (pass.requeue > 0) != tc.requeue {
				t.Errorf("requeue %v, want one: %v", pass.requeue, tc.requeue)
			}
			if (tc.reason == reasonProxyProfileMapPending || tc.reason == reasonProxyProfileMapNotConfirmed) && !strings.Contains(pass.verdict.Message, "replica ") {
				t.Errorf("message %q names no replica", pass.verdict.Message)
			}
			if !strings.Contains(pass.verdict.Message, tc.message) {
				t.Errorf("message %q, want it to hold %q", pass.verdict.Message, tc.message)
			}
			live := &corev1.Secret{}
			if err := cl.Get(context.Background(), client.ObjectKey{Namespace: agent.Namespace, Name: profileIdentitiesSecretName(agent)}, live); err != nil {
				t.Fatal(err)
			}
			record := live.Annotations[profileIdentitiesConfirmedAnnotation]
			if stamped := record == encodeProfileIdentityDigests(profileIdentityDigests(config)) && live.Annotations[profileIdentitiesConfirmedMapAnnotation] == want; stamped != tc.stamped {
				t.Errorf("record %q, map %q; want stamped: %v", record, live.Annotations[profileIdentitiesConfirmedMapAnnotation], tc.stamped)
			}
			if got := live.Annotations[profileIdentitiesRolloutAnnotation]; got != tc.rollout {
				t.Errorf("rollout record %q, want %q", got, tc.rollout)
			}
			// The write clock reads fieldOwner's entry: the stamp is not a write.
			if (tc.stamped || tc.rollout != tc.was) && manager != client.FieldOwner(proxyProfileMapConfirmManager) {
				t.Errorf("stamped under %q, want %q", manager, proxyProfileMapConfirmManager)
			}
			err = cl.Get(context.Background(), client.ObjectKeyFromObject(broker), &corev1.Pod{})
			if restarted := apierrors.IsNotFound(err); restarted != tc.restarted {
				t.Errorf("broker pod deleted: %v (%v), want %v", restarted, err, tc.restarted)
			}
			if deletedDirectly {
				t.Error("the restart deleted the broker pod directly, past its PodDisruptionBudget; want an eviction")
			}
			// No eviction unless restarted or refused: a pod no ReplicaSet of
			// its Deployment controls is never evicted.
			wantEvictions := 0
			if tc.restarted || tc.refusal != nil {
				wantEvictions = 1
			}
			if len(evictions) != wantEvictions || (wantEvictions > 0 && (evictions[0] != "eviction" || evictedUID != string(broker.UID))) {
				t.Errorf("evictions %v, with UID %q; want %d on eviction, with the pod's UID %q", evictions, evictedUID, wantEvictions, broker.UID)
			}
			events := drainEvents(recorder)
			if got := strings.Contains(strings.Join(events, "\n"), reasonProxyProfileMapRestarted); got != tc.restarted {
				t.Errorf("%s Event recorded: %v, want %v", reasonProxyProfileMapRestarted, got, tc.restarted)
			}
			// The Event is recorded after the restarts, so it says what the
			// condition says.
			if tc.reason == reasonProxyProfileMapNotConfirmed {
				i := slices.IndexFunc(events, func(e string) bool { return strings.Contains(e, " "+reasonProxyProfileMapNotConfirmed+" ") })
				if i < 0 || !strings.HasSuffix(events[i], pass.verdict.Message) {
					t.Errorf("events %q; want a %s Event with the message %q", events, reasonProxyProfileMapNotConfirmed, pass.verdict.Message)
				}
			}
		})
	}
}

// The words a restart's eviction that did not go through puts in the
// verdict: the API server's answer, quoted, or the bound for a call that ran
// out of time, whose error client-go words differently from call to call.
func TestProxyEvictionRefusal(t *testing.T) {
	for name, tc := range map[string]struct {
		err      error
		timedOut bool
		want     string
	}{
		"the budget's refusal is quoted": {
			err:  apierrors.NewTooManyRequests("Cannot evict pod as it would violate the pod's disruption budget.", 0),
			want: "its eviction is refused (Cannot evict pod as it would violate the pod's disruption budget); trying again",
		},
		"an error with no API status is quoted": {
			err:  errors.New("dial tcp 10.0.0.1:443: connect: connection refused"),
			want: "its eviction did not complete (dial tcp 10.0.0.1:443: connect: connection refused); trying again",
		},
		"a call that ran out of time names the bound, not the error": {
			err:      errors.New("client rate limiter Wait returned an error: rate: Wait(n=1) would exceed context deadline"),
			timedOut: true,
			want:     "its eviction did not complete within 15s; trying again",
		},
	} {
		t.Run(name, func(t *testing.T) {
			if got := proxyEvictionRefusal(tc.err, tc.timedOut); got != tc.want {
				t.Errorf("got %q, want %q", got, tc.want)
			}
		})
	}
}

// A refused eviction is tried again: the refused pass keeps its verdict and
// its requeue, and the pass at that requeue, when the budget allows it,
// evicts the pod.
func TestARefusedEvictionIsTriedAgainOnALaterPass(t *testing.T) {
	written := time.Date(2026, 12, 10, 12, 0, 0, 0, time.UTC)
	config := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{{ServiceAccount: "sa-a", Profile: "a", Tier: "read"}}}
	agent := a2aTestAgent()
	broker := confirmTestBroker(agent, written.Add(-time.Hour))
	dep, rs := confirmTestBrokerOwners(agent, broker, false)
	evictions := 0
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, identitiesSecretFor(agent, config, ""), dep, rs, broker).
		WithInterceptorFuncs(interceptor.Funcs{SubResourceCreate: func(ctx context.Context, c client.Client, sub string, obj, subResource client.Object, opts ...client.SubResourceCreateOption) error {
			if evictions++; evictions == 1 {
				return apierrors.NewTooManyRequests("Cannot evict pod as it would violate the pod's disruption budget.", 0)
			}
			return c.SubResource(sub).Create(ctx, obj, subResource, opts...)
		}}).Build()
	recorder := record.NewFakeRecorder(16)
	// The broker reports the older map on every read (anyPort repeats the
	// last answer), so the second pass finds it past the bound again.
	r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), OperatorNamespace: "op", Recorder: recorder,
		proxyGeneration:            answers{"cp-a": {on("old")}}.anyPort(t),
		profileIdentitiesWrittenAt: func(*corev1.Secret) (time.Time, bool) { return written, true }}
	// pass runs one pass at now and reports whether the pod is still there and
	// whether the pass recorded the restart's Event.
	pass := func(now time.Time) (proxyProfileMapPass, bool, bool) {
		t.Helper()
		got, err := r.reconcileProxyProfileMap(context.Background(), agent, credentialProxyProfileRead{config: config}, kubeProxyProfileState{}, now)
		if err != nil {
			t.Fatal(err)
		}
		err = cl.Get(context.Background(), client.ObjectKeyFromObject(broker), &corev1.Pod{})
		return got, !apierrors.IsNotFound(err), strings.Contains(strings.Join(drainEvents(recorder), "\n"), reasonProxyProfileMapRestarted)
	}
	refused, present, restarted := pass(written.Add(proxyProfileMapBound))
	if refused.verdict == nil || refused.verdict.Reason != reasonProxyProfileMapNotConfirmed || !strings.Contains(refused.verdict.Message, "its eviction is refused") ||
		refused.requeue != proxyProfileMapRecheck || !present || restarted {
		t.Fatalf("the refused pass: verdict %+v, requeue %v, pod present %v, %s Event %v; want %s naming the refusal, a %v requeue, the pod present, no Event",
			refused.verdict, refused.requeue, present, reasonProxyProfileMapRestarted, restarted, reasonProxyProfileMapNotConfirmed, proxyProfileMapRecheck)
	}
	if _, present, restarted := pass(written.Add(proxyProfileMapBound + refused.requeue)); present || !restarted || evictions != 2 {
		t.Errorf("the next pass: pod present %v, %s Event %v, %d evictions; want the pod evicted on the second, with the Event",
			present, reasonProxyProfileMapRestarted, restarted, evictions)
	}
}

// No profile bound removes the condition; an unread configuration leaves it.
func TestReconcileProxyProfileMapWithoutAMap(t *testing.T) {
	agent := a2aTestAgent()
	r := &PlatformAgentReconciler{Client: fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).Build(), Scheme: setupScheme()}
	pass, err := r.reconcileProxyProfileMap(context.Background(), agent, credentialProxyProfileRead{}, kubeProxyProfileState{}, time.Now())
	if err != nil || pass.verdict != proxyProfileMapTornDown || pass.requeue != 0 {
		t.Errorf("no profile bound: %+v, %v; want the condition removed", pass, err)
	}
	pass, err = r.reconcileProxyProfileMap(context.Background(), agent, credentialProxyProfileRead{err: errors.New("unread")}, kubeProxyProfileState{}, time.Now())
	if err != nil || pass.verdict != nil {
		t.Errorf("an unread configuration: %+v, %v; want nothing written", pass, err)
	}
}

// A pass on a map an earlier pass confirmed reads no replica: the record
// says every proxy held it, and a replica started since mounts it.
func TestASettledMapReadsNoReplica(t *testing.T) {
	agent := a2aTestAgent()
	agent.Status.Conditions = []metav1.Condition{{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionTrue, Reason: reasonProxyProfileMapAllReplicas}}
	config := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{{ServiceAccount: "sa-a", Profile: "a", Tier: "read"}}}
	settled := settledSecretFor(agent, config)
	kp := confirmTestPod(agent, "kp-a", time.Now().Add(-time.Hour))
	cp := confirmTestPod(agent, "cp-a", time.Now().Add(-time.Hour))
	cp.Labels = credentialProxySelector(agent)
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, settled, kp, cp).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), OperatorNamespace: "op", proxyGeneration: answers{}.anyPort(t)}
	held, err := r.kubeProxyHoldsProfileMap(context.Background(), agent, credentialProxyProfileRead{config: config}, time.Now())
	if err != nil || !held.holds {
		t.Errorf("kube-proxy on a settled map: %+v, %v; want held", held, err)
	}
	pass, err := r.reconcileProxyProfileMap(context.Background(), agent, credentialProxyProfileRead{config: config}, kubeProxyProfileState{gate: config}, time.Now())
	if err != nil || pass.verdict != nil || pass.requeue != 0 {
		t.Errorf("a settled map: %+v, %v; want nothing to write or wait for", pass, err)
	}
	// One more profile: the record no longer matches, and the replicas are read.
	grown := credentialProxyProfileConfig{Identities: append(slices.Clone(config.Identities), credentialProxyProfileIdentity{ServiceAccount: "sa-b", Profile: "b", Tier: "read"})}
	if proxyProfileMapSettled(settled, grown) {
		t.Error("a grown map reads as settled")
	}
	// A record without the map it was stamped for (an older operator's) is
	// read once more before it settles.
	if proxyProfileMapSettled(identitiesSecretFor(agent, config, encodeProfileIdentityDigests(profileIdentityDigests(config))), config) {
		t.Error("a record with no confirmed map reads as settled")
	}
}

// settledSecretFor is the identities Secret for c with c recorded confirmed.
func settledSecretFor(agent *agentv1alpha1.PlatformAgent, c credentialProxyProfileConfig) *corev1.Secret {
	s := identitiesSecretFor(agent, c, encodeProfileIdentityDigests(profileIdentityDigests(c)))
	s.Annotations[profileIdentitiesConfirmedMapAnnotation] = profileIdentitiesSHA256(c)
	return s
}

// A write that only drops a profile cuts the record to the profiles left,
// which then equals the new map's digests. It is still read from the
// replicas: each still holds the dropped profile until it loads the new map,
// and the condition says so rather than True on the older map.
func TestAnUnbindIsReadFromTheReplicas(t *testing.T) {
	agent := a2aTestAgent()
	agent.UID = "agent-uid"
	agent.Status.Conditions = []metav1.Condition{{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionTrue, Reason: reasonProxyProfileMapAllReplicas}}
	both := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{
		{ServiceAccount: "sa-a", Profile: "a", Tier: "read"},
		{ServiceAccount: "sa-b", Profile: "b", Tier: "read"},
	}}
	one := credentialProxyProfileConfig{Identities: both.Identities[:1]}
	settled := settledSecretFor(agent, both)
	if err := ctrl.SetControllerReference(agent, settled, setupScheme()); err != nil {
		t.Fatal(err)
	}
	kp := confirmTestPod(agent, "kp-a", time.Now().Add(-time.Hour))
	cp := confirmTestPod(agent, "cp-a", time.Now().Add(-time.Hour))
	cp.Labels = credentialProxySelector(agent)
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, settled, kp, cp).Build()
	old := profileIdentitiesSHA256(both)
	r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), OperatorNamespace: "op",
		proxyGeneration:            answers{"kp-a": {on(old)}, "cp-a": {on(old)}}.anyPort(t),
		profileIdentitiesWrittenAt: func(*corev1.Secret) (time.Time, bool) { return time.Now(), true }}
	ctx := context.Background()
	if _, err := r.ensureProfileIdentitiesSecret(ctx, agent, one); err != nil {
		t.Fatal(err)
	}
	live := &corev1.Secret{}
	if err := cl.Get(ctx, client.ObjectKeyFromObject(settled), live); err != nil {
		t.Fatal(err)
	}
	if !confirmedProfiles(live, one)["a"] {
		t.Error("the profile that stays is no longer confirmed; it would be held")
	}
	held, err := r.kubeProxyHoldsProfileMap(ctx, agent, credentialProxyProfileRead{config: one}, time.Now())
	if err != nil || held.holds {
		t.Errorf("kube-proxy on the older map after an unbind: %+v, %v; want not held", held, err)
	}
	pass, err := r.reconcileProxyProfileMap(ctx, agent, credentialProxyProfileRead{config: one}, kubeProxyProfileState{gate: one}, time.Now())
	if err != nil || pass.verdict == nil || pass.verdict.Reason != reasonProxyProfileMapPending {
		t.Errorf("after an unbind, replicas on the older map: %+v, %v; want %s", pass.verdict, err, reasonProxyProfileMapPending)
	}
}

// Unbind and bind again inside one roll: the map comes back byte for byte to
// the one recorded, but a replica may still hold the map in between, which
// refuses the profile. The write in between cut it from the record, so it is
// held until confirmed afresh. One whose tier changes and changes back is
// the same.
func TestARebindWithinARollIsConfirmedAfresh(t *testing.T) {
	agent := a2aTestAgent()
	ab := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{
		{ServiceAccount: "sa-a", Profile: "a", Tier: "read"},
		{ServiceAccount: "sa-b", Profile: "b", Tier: "read"},
	}}
	a := credentialProxyProfileConfig{Identities: ab.Identities[:1]}
	bWrite := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{ab.Identities[0], {ServiceAccount: "sa-b", Profile: "b", Tier: "write"}}}
	for name, between := range map[string]credentialProxyProfileConfig{"unbound": a, "tier changed": bWrite} {
		t.Run(name, func(t *testing.T) {
			secret := identitiesSecretFor(agent, ab, encodeProfileIdentityDigests(profileIdentityDigests(ab)))
			if err := ctrl.SetControllerReference(agent, secret, setupScheme()); err != nil {
				t.Fatal(err)
			}
			cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, secret).Build()
			r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme()}
			ctx := context.Background()
			for _, c := range []credentialProxyProfileConfig{between, ab} {
				if _, err := r.ensureProfileIdentitiesSecret(ctx, agent, c); err != nil {
					t.Fatal(err)
				}
			}
			held, err := proxyHeldProfiles(ctx, cl, agent, []string{"a", "b"})
			if err != nil {
				t.Fatal(err)
			}
			if !reflect.DeepEqual(held, map[string]bool{"b": true}) {
				t.Errorf("held %v, want b alone: a's entries never changed", held)
			}
			live := &corev1.Secret{}
			if err := cl.Get(ctx, client.ObjectKeyFromObject(secret), live); err != nil {
				t.Fatal(err)
			}
			if proxyProfileMapSettled(live, ab) {
				t.Error("the map reads as settled, so kube-proxy's route reads no replica")
			}
		})
	}
}

// A settled map whose True condition never landed (the exit write failed
// after the record did) gets it back without a read.
func TestASettledMapRestoresItsCondition(t *testing.T) {
	agent := a2aTestAgent()
	config := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{{ServiceAccount: "sa-a", Profile: "a", Tier: "read"}}}
	agent.Status.Conditions = []metav1.Condition{{Type: proxyProfileMapLoadedCondition, Status: metav1.ConditionFalse, Reason: reasonProxyProfileMapPending}}
	settled := settledSecretFor(agent, config)
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, settled).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme(), OperatorNamespace: "op", proxyGeneration: answers{}.anyPort(t)}
	pass, err := r.reconcileProxyProfileMap(context.Background(), agent, credentialProxyProfileRead{config: config}, kubeProxyProfileState{gate: config}, time.Now())
	if err != nil || pass.verdict == nil || pass.verdict.Status != metav1.ConditionTrue {
		t.Errorf("got %+v, %v; want True back", pass, err)
	}
}

// The exec tier is a target only where it renders: with replicas and a name
// it fits. A tier refused (here, a name too long for it) has no pods to read
// and no Deployment to roll, so counting it would hold every new profile.
func TestTheExecTierIsATargetOnlyWhereItRenders(t *testing.T) {
	withExec := func(name string) *agentv1alpha1.PlatformAgent {
		agent := a2aTestAgent()
		agent.Name = name
		if agent.Spec.Deployment == nil {
			agent.Spec.Deployment = &agentv1alpha1.DeploymentSpec{}
		}
		agent.Spec.Deployment.CredentialProxy = &agentv1alpha1.CredentialProxySpec{Exec: &agentv1alpha1.CredentialProxyExecSpec{Replicas: ptr.To(int32(2))}}
		return agent
	}
	names := func(agent *agentv1alpha1.PlatformAgent) []string {
		var out []string
		for _, target := range proxyProfileTargets(agent) {
			out = append(out, target.name)
		}
		return out
	}
	if got := names(withExec("agent")); !slices.Equal(got, []string{proxyNameKubeProxy, proxyNameCredentialProxy, proxyNameExecTier}) {
		t.Errorf("a rendered tier: targets %v, want the exec tier among them", got)
	}
	refused := withExec(strings.Repeat("a", 40))
	if credentialProxyExecTierEnabled(refused) {
		t.Fatal("the case needs a tier the operator refuses")
	}
	if got := names(refused); !slices.Equal(got, []string{proxyNameKubeProxy, proxyNameCredentialProxy}) {
		t.Errorf("a refused tier: targets %v, want kube-proxy and the broker alone", got)
	}
}
