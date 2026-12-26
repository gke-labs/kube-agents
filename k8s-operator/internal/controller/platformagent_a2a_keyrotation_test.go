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
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The overlapped rotation of the capability-signing key (#9150).

type rotationRig struct {
	t        *testing.T
	ctx      context.Context
	r        *PlatformAgentReconciler
	cl       client.Client
	agent    *agentv1alpha1.PlatformAgent
	events   *record.FakeRecorder
	now      time.Time
	jsz      func() (map[string]a2aBusStream, error)
	jszCalls int
}

func newRotationRig(t *testing.T) *rotationRig {
	t.Helper()
	r, cl, agent := taskSigningTestReconciler(t)
	g := &rotationRig{t: t, ctx: context.Background(), r: r, cl: cl, agent: agent,
		events: record.NewFakeRecorder(32), now: time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)}
	r.Recorder = g.events
	r.nowFn = func() time.Time { return g.now }
	r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		g.jszCalls++
		if g.jsz == nil {
			return nil, errors.New("no bus in this test")
		}
		return g.jsz()
	}
	return g
}

func (g *rotationRig) pass() a2aKeyRotationState {
	g.t.Helper()
	st, err := g.r.reconcileA2AKeyRotation(g.ctx, g.agent, a2aCapSigningRotation)
	if err != nil {
		g.t.Fatalf("reconcileA2AKeyRotation: %v", err)
	}
	return st
}

func (g *rotationRig) secret() *corev1.Secret {
	g.t.Helper()
	s := &corev1.Secret{}
	if err := g.cl.Get(g.ctx, types.NamespacedName{Name: a2aCapSigningKeyName(g.agent), Namespace: g.agent.Namespace}, s); err != nil {
		g.t.Fatal(err)
	}
	return s
}

func (g *rotationRig) annotate(key, value string) {
	g.t.Helper()
	s := g.secret()
	setAnnotation(s, key, value)
	if err := g.cl.Update(g.ctx, s); err != nil {
		g.t.Fatal(err)
	}
}

// verifier writes the verifier Deployment with list in its template and the
// given status.
func (g *rotationRig) verifier(list string, status appsv1.DeploymentStatus) {
	g.t.Helper()
	dep := &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{Name: a2aVerifierName(g.agent), Namespace: g.agent.Namespace, Generation: 2},
		Spec: appsv1.DeploymentSpec{Replicas: ptr.To(int32(2)), Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{
			Containers: []corev1.Container{{Name: a2aVerifierContainerName, Env: []corev1.EnvVar{{Name: a2aCapSigningKeysEnvVar, Value: list}}}},
		}}},
	}
	existing := &appsv1.Deployment{}
	if err := g.cl.Get(g.ctx, client.ObjectKeyFromObject(dep), existing); err == nil {
		existing.Spec = dep.Spec
		if err := g.cl.Update(g.ctx, existing); err != nil {
			g.t.Fatal(err)
		}
		dep = existing
	} else if err := g.cl.Create(g.ctx, dep); err != nil {
		g.t.Fatal(err)
	}
	dep.Status = status
	if err := g.cl.Status().Update(g.ctx, dep); err != nil {
		if err := g.cl.Update(g.ctx, dep); err != nil {
			g.t.Fatal(err)
		}
	}
}

func converged() appsv1.DeploymentStatus {
	return appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 2, UpdatedReplicas: 2, ReadyReplicas: 2}
}

func (g *rotationRig) wantEvent(reason string) {
	g.t.Helper()
	select {
	case e := <-g.events.Events:
		if !strings.Contains(e, reason) {
			g.t.Fatalf("event %q, want %s", e, reason)
		}
	default:
		g.t.Fatalf("no event, want %s", reason)
	}
}

func (g *rotationRig) wantNoEvent() {
	g.t.Helper()
	select {
	case e := <-g.events.Events:
		g.t.Fatalf("unexpected event %q", e)
	default:
	}
}

func capAnn(suffix string) string { return a2aCapSigningRotation.annotation(suffix) }

func TestACapSigningKeyRotationWalksItsPhases(t *testing.T) {
	g := newRotationRig(t)

	// Steady: one key listed, nothing in flight, the key's ID and type
	// recorded on the Secret.
	st := g.pass()
	a := st.active.Public
	if st.list != a || st.message != "" || st.requeue != 0 {
		t.Fatalf("steady: %+v", st)
	}
	if ann := g.secret().Annotations; ann[capAnn("active-id")] != a2aKeyID(a) || ann[capAnn("active-type")] != a2aClusterKeyType {
		t.Fatalf("steady annotations %v", ann)
	}
	rv := g.secret().ResourceVersion
	if g.pass(); g.secret().ResourceVersion != rv {
		t.Fatal("a steady pass wrote the Secret")
	}

	// The request stages a new key: both listed, the old one still active.
	g.annotate(capAnn("rotate"), "r1")
	st = g.pass()
	s := g.secret()
	b := string(s.Data["cap-signing-next-public"])
	if st.active.Public != a || st.list != a+","+b || st.reason != a2aKeyRotatingReasonStaged {
		t.Fatalf("staged: %+v", st)
	}
	if s.Annotations[capAnn("rotation-phase")] != a2aKeyPhaseStaged || s.Annotations[capAnn("next-id")] != a2aKeyID(b) ||
		s.Annotations[capAnn("rotate-handled")] != "r1" || string(s.Data[a2aCapSigningSeedKey]) == string(s.Data["cap-signing-next-seed"]) {
		t.Fatalf("staged Secret annotations %v, data %v", s.Annotations, secretDataKeys(s.Data))
	}
	if !strings.Contains(st.message, a2aKeyID(a)) || !strings.Contains(st.message, a2aKeyID(b)) || strings.Contains(st.message, a) || strings.Contains(st.message, b) {
		t.Errorf("staged message names keys by ID only: %q", st.message)
	}
	g.wantEvent(a2aKeyRotationStagedEvent)

	// No verifier yet, then one still rolling: no promotion.
	if st = g.pass(); st.active.Public != a || !strings.Contains(st.message, "not there yet") {
		t.Fatalf("no verifier: %+v", st)
	}
	g.verifier(a+","+b, appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 3, UpdatedReplicas: 2, ReadyReplicas: 2})
	if st = g.pass(); st.active.Public != a || !strings.Contains(st.message, "1 of an earlier spec") {
		t.Fatalf("an earlier replica still up: %+v", st)
	}
	g.wantNoEvent()

	// Converged: promote. The list keeps its order, so the verifier
	// doesn't roll again.
	g.verifier(a+","+b, converged())
	st = g.pass()
	s = g.secret()
	if st.active.Public != b || st.list != a+","+b || st.reason != a2aKeyRotatingReasonDraining {
		t.Fatalf("promoted: %+v", st)
	}
	if string(s.Data[a2aCapSigningPubKey]) != b || string(s.Data["cap-signing-previous-public"]) != a ||
		s.Data["cap-signing-next-seed"] != nil || s.Annotations[capAnn("rotation-phase")] != a2aKeyPhaseDraining ||
		s.Annotations[capAnn("active-id")] != a2aKeyID(b) || s.Annotations[capAnn("previous-id")] != a2aKeyID(a) {
		t.Fatalf("promoted Secret annotations %v, data %v", s.Annotations, secretDataKeys(s.Data))
	}
	if key, ok := readA2AClusterKey(s, a2aCapSigningKeySecret); !ok || key.Public != b {
		t.Fatal("the active seed is not the promoted key")
	}
	g.wantEvent(a2aKeyRotationPromotedEvent)

	// Before the operator's bound has passed, the bus isn't read.
	g.now = g.now.Add(time.Hour)
	if st = g.pass(); st.list != a+","+b || g.jszCalls != 0 {
		t.Fatalf("an hour in: %+v, %d bus reads", st, g.jszCalls)
	}

	// Past the bound: a bucket with no max age, or one that can't be read,
	// holds the drain with both keys listed.
	g.now = g.now.Add(7 * 24 * time.Hour)
	g.jsz = func() (map[string]a2aBusStream, error) {
		return map[string]a2aBusStream{"KV_" + a2aCapBucket: {}}, nil
	}
	if st = g.pass(); st.list != a+","+b || st.reason != a2aKeyRotatingReasonHeld || !strings.Contains(st.message, "no max age") {
		t.Fatalf("no max age: %+v", st)
	}
	g.jsz = nil
	if st = g.pass(); st.list != a+","+b || st.reason != a2aKeyRotatingReasonHeld {
		t.Fatalf("unreadable bus: %+v", st)
	}

	// A bucket aged 14 days keeps the old key listed for 14 days after the
	// promotion (and the kubelet's window), then it is dropped.
	g.jsz = func() (map[string]a2aBusStream, error) {
		return map[string]a2aBusStream{"KV_" + a2aCapBucket: {MaxAge: 14 * 24 * time.Hour}}, nil
	}
	if st = g.pass(); st.list != a+","+b || st.reason != a2aKeyRotatingReasonDraining {
		t.Fatalf("14-day bucket at day 7: %+v", st)
	}
	g.wantNoEvent()
	g.now = g.now.Add(7 * 24 * time.Hour)
	st = g.pass()
	s = g.secret()
	if st.list != b || st.message != "" || s.Data["cap-signing-previous-public"] != nil || s.Annotations[capAnn("rotation-phase")] != "" {
		t.Fatalf("dropped: %+v; Secret annotations %v, data %v", st, s.Annotations, secretDataKeys(s.Data))
	}
	g.wantEvent(a2aKeyRotationFinishedEvent)
	rv = s.ResourceVersion
	if st = g.pass(); st.list != b || g.secret().ResourceVersion != rv {
		t.Fatalf("after the drop: %+v, Secret written again", st)
	}
}

// Promotion waits for every verifier replica to run the template listing
// both keys.
func TestNoPromotionUntilEveryVerifierReplicaListsBoth(t *testing.T) {
	for name, tc := range map[string]struct {
		list   func(a, b string) string
		status appsv1.DeploymentStatus
	}{
		"rendered with the old list":      {func(a, b string) string { return a }, converged()},
		"generation not yet observed":     {nil, appsv1.DeploymentStatus{ObservedGeneration: 1, Replicas: 2, UpdatedReplicas: 2, ReadyReplicas: 2}},
		"one replica on the old template": {nil, appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 2, UpdatedReplicas: 1, ReadyReplicas: 2}},
		"an old pod still up":             {nil, appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 3, UpdatedReplicas: 2, ReadyReplicas: 3}},
		"an old pod still terminating":    {nil, appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 2, UpdatedReplicas: 2, ReadyReplicas: 2, TerminatingReplicas: ptr.To(int32(1))}},
		"short of ready":                  {nil, appsv1.DeploymentStatus{ObservedGeneration: 2, Replicas: 2, UpdatedReplicas: 2, ReadyReplicas: 1}},
	} {
		t.Run(name, func(t *testing.T) {
			g := newRotationRig(t)
			a := g.pass().active.Public
			g.annotate(capAnn("rotate"), "r1")
			b := strings.TrimPrefix(g.pass().list, a+",")
			list := a + "," + b
			if tc.list != nil {
				list = tc.list(a, b)
			}
			g.verifier(list, tc.status)
			if st := g.pass(); st.active.Public != a || st.reason != a2aKeyRotatingReasonStaged {
				t.Fatalf("promoted early: %+v", st)
			}
		})
	}
}

// An operator from before rotation reads the active seed from a Secret in
// the middle of one and writes nothing.
func TestAnOperatorBeforeRotationLeavesAMidRotationSecretAlone(t *testing.T) {
	g := newRotationRig(t)
	g.pass()
	g.annotate(capAnn("rotate"), "r1")
	staged := g.pass()
	check := func(phase, wantActive string) {
		t.Helper()
		rv := g.secret().ResourceVersion
		key, err := g.r.ensureA2AClusterKeySecret(g.ctx, g.agent, a2aCapSigningKeySecret)
		if err != nil {
			t.Fatalf("%s: ensure: %v", phase, err)
		}
		// Key IDs only: the key struct holds the seed.
		if key.Public != wantActive || g.secret().ResourceVersion != rv {
			t.Fatalf("%s: ensure returned key %s, want %s with no write", phase, a2aKeyID(key.Public), a2aKeyID(wantActive))
		}
	}
	check("staged", staged.active.Public)
	g.verifier(staged.list, converged())
	promoted := g.pass()
	check("draining", promoted.active.Public)
}

// A staged key that can't be read stops the rotation: the active key keeps
// signing and is listed alone.
func TestAStagedKeyThatCantBeReadStopsTheRotation(t *testing.T) {
	g := newRotationRig(t)
	a := g.pass().active.Public
	g.annotate(capAnn("rotate"), "r1")
	g.pass()
	g.wantEvent(a2aKeyRotationStagedEvent)
	s := g.secret()
	s.Data["cap-signing-next-seed"] = []byte("not a seed")
	if err := g.cl.Update(g.ctx, s); err != nil {
		t.Fatal(err)
	}
	if st := g.pass(); st.list != a || st.message != "" {
		t.Fatalf("after a corrupt staged key: %+v", st)
	}
	g.wantEvent(a2aKeyRotationStoppedEvent)
	if s := g.secret(); s.Data["cap-signing-next-seed"] != nil || s.Annotations[capAnn("rotation-phase")] != "" {
		t.Fatalf("the stopped rotation left annotations %v, data %v", s.Annotations, secretDataKeys(s.Data))
	}
}

// The verifier is rendered with what the rotation lists, and A2AKeyRotating
// reports it while one is in flight.
func TestTheVerifierAndTheConditionFollowARotation(t *testing.T) {
	withDispatcher(t)
	r, cl, agent := taskSigningTestReconciler(t)
	r.Recorder = record.NewFakeRecorder(32)
	ctx := context.Background()
	req := ctrl.Request{NamespacedName: types.NamespacedName{Name: agent.Name, Namespace: agent.Namespace}}
	for i := 0; i < 2; i++ {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	letTheGatewayThrough(t, ctx, cl, r, req, agent)
	secret := &corev1.Secret{}
	key := types.NamespacedName{Name: a2aCapSigningKeyName(agent), Namespace: agent.Namespace}
	if err := cl.Get(ctx, key, secret); err != nil {
		t.Fatal(err)
	}
	setAnnotation(secret, capAnn("rotate"), "r1")
	if err := cl.Update(ctx, secret); err != nil {
		t.Fatal(err)
	}
	// Staged: the pass comes back to check the verifier's rollout, since the
	// operator doesn't watch the Secret.
	if res, err := r.Reconcile(ctx, req); err != nil {
		t.Fatal(err)
	} else if res.RequeueAfter <= 0 || res.RequeueAfter > a2aKeyRotationStagedRequeue {
		t.Fatalf("staged pass requeues after %v, want within %v", res.RequeueAfter, a2aKeyRotationStagedRequeue)
	}
	if err := cl.Get(ctx, key, secret); err != nil {
		t.Fatal(err)
	}
	active, _ := readA2AClusterKey(secret, a2aCapSigningKeySecret)
	want := active.Public + "," + string(secret.Data["cap-signing-next-public"])
	verifier := &appsv1.Deployment{}
	if err := cl.Get(ctx, types.NamespacedName{Name: a2aVerifierName(agent), Namespace: agent.Namespace}, verifier); err != nil {
		t.Fatal(err)
	}
	if got := a2aKeyReaderList(verifier.Spec.Template.Spec, a2aVerifierContainerName, a2aCapSigningKeysEnvVar); got != want {
		t.Fatalf("the verifier lists %d bytes, want both keys (%d bytes)", len(got), len(want))
	}
	live := &agentv1alpha1.PlatformAgent{}
	if err := cl.Get(ctx, req.NamespacedName, live); err != nil {
		t.Fatal(err)
	}
	cond := meta.FindStatusCondition(live.Status.Conditions, a2aKeyRotatingConditionType)
	if cond == nil || cond.Status != metav1.ConditionTrue || cond.Reason != a2aKeyRotatingReasonStaged {
		t.Fatalf("A2AKeyRotating = %+v, want True/Staged", cond)
	}

	// The verifier's rollout completes: the pass promotes, the condition
	// moves to Draining, and the pass requeues no later than the drop.
	verifier.Status = appsv1.DeploymentStatus{ObservedGeneration: verifier.Generation, Replicas: 1, UpdatedReplicas: 1, ReadyReplicas: 1}
	if verifier.Spec.Replicas != nil {
		n := *verifier.Spec.Replicas
		verifier.Status.Replicas, verifier.Status.UpdatedReplicas, verifier.Status.ReadyReplicas = n, n, n
	}
	if err := cl.Status().Update(ctx, verifier); err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC().Truncate(time.Second)
	r.nowFn = func() time.Time { return now }
	r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		return map[string]a2aBusStream{"KV_" + a2aCapBucket: {MaxAge: time.Hour}}, nil
	}
	res, err := r.Reconcile(ctx, req)
	if err != nil {
		t.Fatal(err)
	}
	condition := func() *metav1.Condition {
		t.Helper()
		if err := cl.Get(ctx, req.NamespacedName, live); err != nil {
			t.Fatal(err)
		}
		return meta.FindStatusCondition(live.Status.Conditions, a2aKeyRotatingConditionType)
	}
	if cond = condition(); cond == nil || cond.Reason != a2aKeyRotatingReasonDraining {
		t.Fatalf("after the rollout, A2AKeyRotating = %+v, want Draining", cond)
	}
	bound, _, err := r.a2aCapBucketAgeFor(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	due := now.Add(bound + a2aBusKubeletSyncWindow)
	if res.RequeueAfter <= 0 || res.RequeueAfter > due.Sub(now) {
		t.Fatalf("draining pass requeues after %v, want within %v", res.RequeueAfter, due.Sub(now))
	}
	if !strings.Contains(cond.Message, due.Format(time.RFC3339)) {
		t.Fatalf("Draining message %q doesn't give the drop time %s", cond.Message, due.Format(time.RFC3339))
	}

	// Two seconds before the drop, the pass comes back at the drop.
	now = due.Add(-2 * time.Second)
	if res, err := r.Reconcile(ctx, req); err != nil {
		t.Fatal(err)
	} else if res.RequeueAfter <= 0 || res.RequeueAfter > 2*time.Second {
		t.Fatalf("two seconds before the drop, the pass requeues after %v", res.RequeueAfter)
	}

	// At the drop time, a bus that can't be read holds the drain. Nothing
	// but the condition changes in this pass, so only its own check gets
	// it written.
	now = due
	r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		return nil, errors.New("no bus report")
	}
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatal(err)
	}
	if cond = condition(); cond == nil || cond.Reason != a2aKeyRotatingReasonHeld {
		t.Fatalf("with no bus report, A2AKeyRotating = %+v, want Held", cond)
	}

	// Past the drop: the verifier lists the new key alone and the
	// condition is removed.
	r.busStreamState = func(context.Context, *agentv1alpha1.PlatformAgent) (map[string]a2aBusStream, error) {
		return map[string]a2aBusStream{"KV_" + a2aCapBucket: {MaxAge: time.Hour}}, nil
	}
	now = due
	if _, err := r.Reconcile(ctx, req); err != nil {
		t.Fatal(err)
	}
	if cond = condition(); cond != nil {
		t.Fatalf("after the drop, A2AKeyRotating = %+v, want it removed", cond)
	}
	if err := cl.Get(ctx, types.NamespacedName{Name: a2aVerifierName(agent), Namespace: agent.Namespace}, verifier); err != nil {
		t.Fatal(err)
	}
	if got := a2aKeyReaderList(verifier.Spec.Template.Spec, a2aVerifierContainerName, a2aCapSigningKeysEnvVar); got != string(secret.Data["cap-signing-next-public"]) {
		t.Fatalf("after the drop the verifier lists %d bytes, want the new key alone", len(got))
	}
}

// The shared rollout reader leaves BusCredentialsReady as it was: over a
// grid of Deployment states, it reports serving exactly where the reader
// before it did, an old surge pod included. Only the rotation asks for no
// earlier replica.
func TestBusCredentialsReadyIsUnchangedByTheSharedReader(t *testing.T) {
	before := func(dep *appsv1.Deployment) bool {
		desired := int32(1)
		if dep.Spec.Replicas != nil {
			desired = *dep.Spec.Replicas
		}
		return dep.Status.ObservedGeneration >= dep.Generation && dep.Status.UpdatedReplicas >= desired &&
			dep.Status.ReadyReplicas > 0 && dep.Status.ReadyReplicas >= desired
	}
	var stricterForRotation int
	for _, desired := range []int32{1, 2} {
		for _, observed := range []int64{1, 2} {
			for updated := int32(0); updated <= 3; updated++ {
				for ready := int32(0); ready <= 3; ready++ {
					for total := int32(0); total <= 4; total++ {
						for _, terminating := range []*int32{nil, ptr.To(int32(0)), ptr.To(int32(1))} {
							dep := &appsv1.Deployment{
								ObjectMeta: metav1.ObjectMeta{Name: a2aCalloutName(a2aTestAgent()), Namespace: "test-ns", Generation: 2},
								Spec:       appsv1.DeploymentSpec{Replicas: ptr.To(desired)},
								Status: appsv1.DeploymentStatus{ObservedGeneration: observed, UpdatedReplicas: updated,
									ReadyReplicas: ready, Replicas: total, TerminatingReplicas: terminating},
							}
							scheme := setupScheme()
							agent := a2aTestAgent()
							cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).
								WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).Build()
							r := &PlatformAgentReconciler{Client: cl, Scheme: scheme}
							if err := r.setBusCredentialsReady(context.Background(), agent, dep, false, "v"); err != nil {
								t.Fatal(err)
							}
							serving := meta.FindStatusCondition(agent.Status.Conditions, busCredentialsReadyCondition).Reason == busCredsReasonServing
							name := fmt.Sprintf("desired %d observed %d updated %d ready %d total %d terminating %v", desired, observed, updated, ready, total, terminating)
							if serving != before(dep) {
								t.Errorf("%s: serving %v now, %v before", name, serving, before(dep))
							}
							if serving && !readA2ADeploymentRollout(dep).complete() {
								stricterForRotation++
							}
						}
					}
				}
			}
		}
	}
	if stricterForRotation == 0 {
		t.Error("the rotation's reader is no stricter than the callout's on any state")
	}
}

// promoted drives a rig through staging and promotion, and returns the old
// key, the new one and the time of the promotion.
func (g *rotationRig) promoted() (string, string, time.Time) {
	g.t.Helper()
	a := g.pass().active.Public
	g.annotate(capAnn("rotate"), "r1")
	b := strings.TrimPrefix(g.pass().list, a+",")
	g.verifier(a+","+b, converged())
	if st := g.pass(); st.active.Public != b || st.reason != a2aKeyRotatingReasonDraining {
		g.t.Fatalf("not promoted: %+v", st)
	}
	for len(g.events.Events) > 0 {
		<-g.events.Events
	}
	return a, b, g.now
}

func bucketAged(age time.Duration) func() (map[string]a2aBusStream, error) {
	return func() (map[string]a2aBusStream, error) {
		return map[string]a2aBusStream{"KV_" + a2aCapBucket: {MaxAge: age}}, nil
	}
}

// A rotate value set during a rotation isn't lost: the rotation in flight
// runs to its drop, and the next pass starts the next one, for the new
// value. One more pass with the value unchanged starts nothing more.
func TestARotateValueSetDuringARotationStartsTheNextOne(t *testing.T) {
	g := newRotationRig(t)
	g.jsz = bucketAged(time.Hour)
	a, b, at := g.promoted()
	g.annotate(capAnn("rotate"), "r2")
	if st := g.pass(); st.list != a+","+b || st.reason != a2aKeyRotatingReasonDraining {
		t.Fatalf("r2 set while draining: %+v, want the drain to carry on", st)
	}
	if h := g.secret().Annotations[capAnn("rotate-handled")]; h != "r1" {
		t.Fatalf("rotate-handled = %q while draining, want r1", h)
	}
	g.wantNoEvent()

	g.now = at.Add(7*24*time.Hour + a2aBusKubeletSyncWindow)
	if st := g.pass(); st.list != b {
		t.Fatalf("at the drop: %+v, want b alone", st)
	}
	g.wantEvent(a2aKeyRotationFinishedEvent)

	st := g.pass()
	s := g.secret()
	c := string(s.Data["cap-signing-next-public"])
	if c == "" || c == a || c == b || st.active.Public != b || st.list != b+","+c || st.reason != a2aKeyRotatingReasonStaged {
		t.Fatalf("after the drop: %+v, want a new key staged beside b", st)
	}
	if h := s.Annotations[capAnn("rotate-handled")]; h != "r2" {
		t.Fatalf("rotate-handled = %q, want r2", h)
	}
	g.wantEvent(a2aKeyRotationStagedEvent)

	rv := s.ResourceVersion
	if st := g.pass(); st.list != b+","+c || st.reason != a2aKeyRotatingReasonStaged {
		t.Fatalf("one more pass: %+v, want the same staged rotation", st)
	}
	if g.secret().ResourceVersion != rv {
		t.Fatal("one more pass with r2 unchanged wrote the Secret")
	}
	g.wantNoEvent()
}

// The old key stays listed for the drain plus the kubelet's sync window,
// since the gateway may sign with it until its mounted file follows the
// promotion; and the drain is the longer of the operator's bound and the
// bucket's own age.
func TestTheDrainCountsTheKubeletWindowAndTheLongerAge(t *testing.T) {
	for name, tc := range map[string]struct {
		bucket time.Duration
		drain  time.Duration
	}{
		"a bucket aged as the bound":      {7 * 24 * time.Hour, 7 * 24 * time.Hour},
		"a bucket shorter than the bound": {24 * time.Hour, 7 * 24 * time.Hour},
		"a bucket longer than the bound":  {10 * 24 * time.Hour, 10 * 24 * time.Hour},
	} {
		t.Run(name, func(t *testing.T) {
			g := newRotationRig(t)
			g.jsz = bucketAged(tc.bucket)
			a, b, at := g.promoted()
			due := at.Add(tc.drain + a2aBusKubeletSyncWindow)
			g.now = due.Add(-time.Second)
			if st := g.pass(); st.list != a+","+b || st.reason != a2aKeyRotatingReasonDraining || !strings.Contains(st.message, due.UTC().Format(time.RFC3339)) || st.requeue <= 0 || st.requeue > time.Second {
				t.Fatalf("a second before %s: %+v, want a requeue at the drop", due, st)
			}
			g.wantNoEvent()
			g.now = due
			if st := g.pass(); st.list != b {
				t.Fatalf("at %s: %+v", due, st)
			}
			g.wantEvent(a2aKeyRotationFinishedEvent)
		})
	}
}

// The drain decides on the pass's one clock read. A wall clock stepped back
// between two reads would otherwise take the bound as not yet reached in
// the drain, skip the bucket's own age, and finish against the earlier read.
func TestTheDrainDecidesOnOneClockRead(t *testing.T) {
	g := newRotationRig(t)
	g.jsz = bucketAged(10 * 24 * time.Hour)
	a, b, at := g.promoted()
	bound := at.Add(7*24*time.Hour + a2aBusKubeletSyncWindow)
	reads := 0
	g.r.nowFn = func() time.Time {
		reads++
		if reads == 1 {
			return bound
		}
		return bound.Add(-time.Second)
	}
	if st := g.pass(); st.list != a+","+b || st.reason != a2aKeyRotatingReasonDraining {
		t.Fatalf("at the bound with the clock stepped back: %+v, want still draining on the bucket's age", st)
	}
	g.wantNoEvent()
}

// A rotation this operator can't read safely is held: the Secret's keys stay
// listed, nothing is written, and the condition says why. A later operator,
// rolled back from, may write a phase, a time or a key type this one
// doesn't know.
func TestARotationThisOperatorCantReadIsHeld(t *testing.T) {
	for name, tc := range map[string]struct {
		staged bool
		ann    string
		value  string
		want   string
	}{
		"an unknown phase, staged":          {true, "rotation-phase", "rehearsing", "rehearsing"},
		"an unknown phase, draining":        {false, "rotation-phase", "rehearsing", "rehearsing"},
		"a staged key of another type":      {true, "next-type", "ml-dsa-65", "ml-dsa-65"},
		"a staged key with no type":         {true, "next-type", "", `""`},
		"a previous key of another type":    {false, "previous-type", "ml-dsa-65", "ml-dsa-65"},
		"a drain start that isn't RFC 3339": {false, "rotation-phase-since", "2026-12-15 12:00", "not an RFC 3339 time"},
		"a drain start that is a word":      {false, "rotation-phase-since", "yesterday", "not an RFC 3339 time"},
	} {
		t.Run(name, func(t *testing.T) {
			g := newRotationRig(t)
			g.jsz = bucketAged(time.Hour)
			var want string
			if tc.staged {
				g.pass()
				g.annotate(capAnn("rotate"), "r1")
				want = g.pass().list
				g.verifier(want, converged())
			} else {
				a, b, _ := g.promoted()
				want = a + "," + b
			}
			for len(g.events.Events) > 0 {
				<-g.events.Events
			}
			g.annotate(capAnn(tc.ann), tc.value)
			rv := g.secret().ResourceVersion
			// Long past any drain: still held.
			g.now = g.now.Add(30 * 24 * time.Hour)
			st := g.pass()
			if st.list != want || st.reason != a2aKeyRotatingReasonHeld || !strings.Contains(st.message, tc.want) || st.requeue == 0 {
				t.Fatalf("%+v, want held listing both", st)
			}
			if g.secret().ResourceVersion != rv {
				t.Fatal("a held rotation wrote the Secret")
			}
			g.wantNoEvent()
		})
	}
}

// A previous key of a type this operator doesn't know is held even when its
// public half isn't a key this operator can read, as a later operator's key
// of another algorithm wouldn't be: it is neither listed nor deleted.
func TestAForeignPreviousKeyIsHeldNotDeleted(t *testing.T) {
	g := newRotationRig(t)
	g.jsz = bucketAged(time.Hour)
	_, b, _ := g.promoted()
	s := g.secret()
	s.Data["cap-signing-previous-public"] = []byte("mldsa65:not-an-nkey")
	setAnnotation(s, capAnn("previous-type"), "ml-dsa-65")
	if err := g.cl.Update(g.ctx, s); err != nil {
		t.Fatal(err)
	}
	rv := g.secret().ResourceVersion
	g.now = g.now.Add(30 * 24 * time.Hour)
	st := g.pass()
	if st.list != b || st.reason != a2aKeyRotatingReasonHeld || !strings.Contains(st.message, "ml-dsa-65") {
		t.Fatalf("%+v, want held listing the active key", st)
	}
	s = g.secret()
	if s.ResourceVersion != rv || string(s.Data["cap-signing-previous-public"]) != "mldsa65:not-an-nkey" {
		t.Fatal("the foreign previous key was written over")
	}
	g.wantNoEvent()
}

// An active key whose recorded type this operator doesn't know is never
// overwritten, and no rotation starts from it: held, as the slots of a
// rotation are.
func TestAForeignActiveKeyTypeIsHeld(t *testing.T) {
	g := newRotationRig(t)
	a := g.pass().active.Public
	g.annotate(capAnn("active-type"), "ml-dsa-65")
	g.annotate(capAnn("rotate"), "r1")
	rv := g.secret().ResourceVersion
	st := g.pass()
	if st.list != a || st.reason != a2aKeyRotatingReasonHeld || !strings.Contains(st.message, "ml-dsa-65") {
		t.Fatalf("%+v, want held", st)
	}
	s := g.secret()
	if s.ResourceVersion != rv || s.Annotations[capAnn("active-type")] != "ml-dsa-65" || s.Data["cap-signing-next-seed"] != nil {
		t.Fatalf("the Secret was written: annotations %v, data %v", s.Annotations, secretDataKeys(s.Data))
	}
	g.wantNoEvent()
}

// The same in a rotation's phases: a foreign active type recorded while
// staged or draining holds the rotation, unadvanced and unwritten.
func TestAForeignActiveKeyTypeHoldsARotationInFlight(t *testing.T) {
	t.Run("staged", func(t *testing.T) {
		g := newRotationRig(t)
		a := g.pass().active.Public
		g.annotate(capAnn("rotate"), "r1")
		b := strings.TrimPrefix(g.pass().list, a+",")
		g.verifier(a+","+b, converged())
		for len(g.events.Events) > 0 {
			<-g.events.Events
		}
		g.annotate(capAnn("active-type"), "ml-dsa-65")
		rv := g.secret().ResourceVersion
		st := g.pass()
		if st.active.Public != a || st.list != a+","+b || st.reason != a2aKeyRotatingReasonHeld || !strings.Contains(st.message, "ml-dsa-65") {
			t.Fatalf("%+v, want held with both keys and the old one signing", st)
		}
		if g.secret().ResourceVersion != rv {
			t.Fatal("the Secret was written: the rotation advanced")
		}
		g.wantNoEvent()
	})
	t.Run("draining", func(t *testing.T) {
		g := newRotationRig(t)
		g.jsz = bucketAged(time.Hour)
		a, b, _ := g.promoted()
		g.annotate(capAnn("active-type"), "ml-dsa-65")
		rv := g.secret().ResourceVersion
		g.now = g.now.Add(30 * 24 * time.Hour)
		st := g.pass()
		if st.list != a+","+b || st.reason != a2aKeyRotatingReasonHeld {
			t.Fatalf("%+v, want held with both keys listed past the drain", st)
		}
		if g.secret().ResourceVersion != rv {
			t.Fatal("the Secret was written: the old key was dropped")
		}
		g.wantNoEvent()
	})
}

// An active key of a foreign type whose seed this operator can't read is
// not replaced: the ensure would generate a fresh key over it, so the pass
// stops first with the reason, and the Secret is left exactly as it is.
func TestAForeignActiveKeyThisOperatorCantReadIsNotReplaced(t *testing.T) {
	g := newRotationRig(t)
	g.pass()
	s := g.secret()
	s.Data["cap-signing-seed"] = []byte("mldsa65-seed:not-an-nkey")
	s.Data["cap-signing-public"] = []byte("mldsa65:not-an-nkey")
	setAnnotation(s, capAnn("active-type"), "ml-dsa-65")
	if err := g.cl.Update(g.ctx, s); err != nil {
		t.Fatal(err)
	}
	rv := g.secret().ResourceVersion
	_, err := g.r.reconcileA2AKeyRotation(g.ctx, g.agent, a2aCapSigningRotation)
	if err == nil || !strings.Contains(err.Error(), "ml-dsa-65") || !strings.Contains(err.Error(), "won't replace") {
		t.Fatalf("err = %v, want the pass stopped naming the type", err)
	}
	s = g.secret()
	if s.ResourceVersion != rv || string(s.Data["cap-signing-seed"]) != "mldsa65-seed:not-an-nkey" {
		t.Fatal("the foreign active key was replaced")
	}
	g.wantNoEvent()
}

// getFailsOnce fails its first Get, as an API server that times out once
// would, and reads through after that.
type getFailsOnce struct {
	client.Reader
	failed bool
}

func (f *getFailsOnce) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	if !f.failed {
		f.failed = true
		return errors.New("the API server timed out")
	}
	return f.Reader.Get(ctx, key, obj, opts...)
}

// A failed read of the key's Secret stops the pass with the error: only a
// missing Secret is the ensure's to create. Read as missing, it would let the
// ensure, whose own read can succeed, replace a foreign active key.
func TestAFailedReadOfTheKeyStopsThePassBeforeTheEnsure(t *testing.T) {
	g := newRotationRig(t)
	g.pass()
	s := g.secret()
	s.Data["cap-signing-seed"] = []byte("mldsa65-seed:not-an-nkey")
	s.Data["cap-signing-public"] = []byte("mldsa65:not-an-nkey")
	setAnnotation(s, capAnn("active-type"), "ml-dsa-65")
	if err := g.cl.Update(g.ctx, s); err != nil {
		t.Fatal(err)
	}
	rv := g.secret().ResourceVersion
	g.r.APIReader = &getFailsOnce{Reader: g.cl}
	_, err := g.r.reconcileA2AKeyRotation(g.ctx, g.agent, a2aCapSigningRotation)
	if err == nil || !strings.Contains(err.Error(), "timed out") {
		t.Fatalf("err = %v, want the read's error", err)
	}
	s = g.secret()
	if s.ResourceVersion != rv || string(s.Data["cap-signing-seed"]) != "mldsa65-seed:not-an-nkey" {
		t.Fatal("the foreign active key was replaced after a failed read")
	}
	g.wantNoEvent()
}

// listFailer fails every List, as an API server that can't list
// AgentProfiles would.
type listFailer struct{ client.Client }

func (listFailer) List(context.Context, client.ObjectList, ...client.ListOption) error {
	return errors.New("the API server is unavailable")
}

// The drain holds, and the pass doesn't fail, when the operator's bound for
// the bucket's age can't be read: a failed read never lets the drop through.
func TestTheDrainHoldsWhenItsBoundCantBeRead(t *testing.T) {
	g := newRotationRig(t)
	g.jsz = bucketAged(time.Hour)
	a, b, _ := g.promoted()
	g.r.Client = listFailer{g.cl}
	g.now = g.now.Add(30 * 24 * time.Hour)
	st := g.pass()
	if st.list != a+","+b || st.reason != a2aKeyRotatingReasonHeld || !strings.Contains(st.message, "bound") {
		t.Fatalf("%+v, want held listing both", st)
	}
	g.wantNoEvent()
}

// An annotation value goes into the condition message cut short: whoever
// can write the Secret sets it, and the message has a size limit.
func TestAnAnnotationValueInTheMessageIsCutShort(t *testing.T) {
	g := newRotationRig(t)
	g.pass()
	g.annotate(capAnn("rotation-phase"), strings.Repeat("x", 40000))
	st := g.pass()
	if st.reason != a2aKeyRotatingReasonHeld || len(st.message) > 1024 {
		t.Fatalf("held message of %d bytes, reason %q", len(st.message), st.reason)
	}
}

// The Ready status writer writes A2AKeyRotating when it is the only thing
// that changed: each phase, a hold, and its removal.
func TestTheReadyWriterFollowsTheRotationCondition(t *testing.T) {
	r, stored, state := settledA2AInstall(t)
	ctx := context.Background()
	for _, st := range []a2aKeyRotationState{
		{reason: a2aKeyRotatingReasonDraining, message: "draining"},
		{reason: a2aKeyRotatingReasonHeld, message: "held"},
		{},
	} {
		state.keyRotation = st
		if _, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state); err != nil {
			t.Fatal(err)
		}
		live := &agentv1alpha1.PlatformAgent{}
		if err := r.Get(ctx, client.ObjectKeyFromObject(stored), live); err != nil {
			t.Fatal(err)
		}
		cond := meta.FindStatusCondition(live.Status.Conditions, a2aKeyRotatingConditionType)
		switch {
		case st.message == "" && cond != nil:
			t.Fatalf("A2AKeyRotating = %+v, want it removed", cond)
		case st.message != "" && (cond == nil || cond.Reason != st.reason || cond.Message != st.message):
			t.Fatalf("A2AKeyRotating = %+v, want %s %q", cond, st.reason, st.message)
		}
		stored = live
	}
}
