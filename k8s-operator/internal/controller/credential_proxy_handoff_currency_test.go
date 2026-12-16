package controller

import (
	"context"
	"maps"
	"net/http"
	"strconv"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// handoffRollout is a broker Deployment mid-rollout for the #9535 tests: two
// ReplicaSets, one broker pod on each, each pod answering /control/status
// from its own fake server.
type handoffRollout struct {
	agent   *agentv1alpha1.PlatformAgent
	cl      client.Client
	r       *PlatformAgentReconciler
	dep     *appsv1.Deployment
	oldSrv  *fakeBrokerPodServer
	newSrv  *fakeBrokerPodServer
	oldPod  *corev1.Pod
	newPod  *corev1.Pod
	oldRS   *appsv1.ReplicaSet
	newRS   *appsv1.ReplicaSet
	cleanup func()
}

type handoffRolloutOpts struct {
	// oldRevision and newRevision are the ReplicaSets' revisions; the pod
	// called "new" is on the ReplicaSet at newRevision.
	oldRevision, newRevision int64
	// oldState and newState are the pods' broker states.
	oldState, newState string
	newWarm            bool
	// newOwned: the new pod is controlled by its ReplicaSet. When false it
	// only carries the broker's labels and template annotations.
	newOwned bool
	// newRestartedAt is put on the new pod and the Deployment's template,
	// as `kubectl rollout restart` does.
	newRestartedAt string
	// unobserved: the Deployment controller hasn't observed the spec yet.
	unobserved bool
	// lookalikeRevision, when set, adds a ReplicaSet with the broker's
	// labels at that revision that the Deployment doesn't control.
	lookalikeRevision int64
}

func newHandoffRollout(t *testing.T, o handoffRolloutOpts) *handoffRollout {
	t.Helper()
	scheme := setupScheme()
	agent := sizingAgent(sizingProfileAuto, sizingProfileMedium, nil, nil)
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent).Build()
	seed := &PlatformAgentReconciler{Client: cl, APIReader: cl, Scheme: scheme}
	ctx := context.Background()
	if err := seed.ensureCredentialProxyControlSecret(ctx, agent); err != nil {
		t.Fatal(err)
	}
	bearer, ok, err := seed.readCredentialProxyControlBearer(ctx, agent)
	if err != nil || !ok {
		t.Fatalf("bearer read failed: ok=%v err=%v", ok, err)
	}

	oldSrv := newFakeBrokerPodServer(bearer, o.oldState, true, 0, false)
	newSrv := newFakeBrokerPodServer(bearer, o.newState, o.newWarm, 0, false)
	portMap := map[string]string{
		"127.0.0.10": oldSrv.host + ":" + oldSrv.port,
		"127.0.0.11": newSrv.host + ":" + newSrv.port,
	}
	rt := roundTripFunc(func(req *http.Request) (*http.Response, error) {
		cloned := req.Clone(req.Context())
		if target, found := portMap[req.URL.Hostname()]; found {
			cloned.URL.Host = target
		}
		return http.DefaultTransport.RoundTrip(cloned)
	})

	// One stamped template for both pods: an edit by another manager leaves
	// the operator's hash annotation as it was.
	dep := buildCredentialProxyDeployment(agent, "hash-medium")
	stampCredentialProxyTemplateHash(&dep.Spec.Template)
	if o.newRestartedAt != "" {
		dep.Spec.Template.Annotations[kubectlRestartedAtAnnotation] = o.newRestartedAt
	}
	dep.UID = types.UID("broker-deployment-uid")
	if err := cl.Create(ctx, dep); err != nil {
		t.Fatal(err)
	}
	dep.Generation = 2
	dep.Status.ObservedGeneration = 2
	if o.unobserved {
		dep.Status.ObservedGeneration = 1
	}

	rs := func(name string, revision int64) *appsv1.ReplicaSet {
		set := &appsv1.ReplicaSet{
			ObjectMeta: metav1.ObjectMeta{
				Name:        name,
				Namespace:   agent.Namespace,
				Labels:      credentialProxySelector(agent),
				Annotations: map[string]string{a2aDeploymentRevisionAnnotation: strconv.FormatInt(revision, 10)},
				UID:         types.UID(name + "-uid"),
				OwnerReferences: []metav1.OwnerReference{{
					APIVersion: "apps/v1", Kind: "Deployment", Name: dep.Name, UID: dep.UID,
					Controller: ptr.To(true),
				}},
			},
			Spec: appsv1.ReplicaSetSpec{Selector: dep.Spec.Selector, Template: dep.Spec.Template},
		}
		if err := cl.Create(ctx, set); err != nil {
			t.Fatal(err)
		}
		return set
	}
	oldRS := rs(credentialProxyName(agent)+"-old", o.oldRevision)
	newRS := rs(credentialProxyName(agent)+"-new", o.newRevision)
	if o.lookalikeRevision > 0 {
		lookalike := rs(credentialProxyName(agent)+"-lookalike", o.lookalikeRevision)
		lookalike.OwnerReferences = nil
		if err := cl.Update(ctx, lookalike); err != nil {
			t.Fatal(err)
		}
	}

	pod := func(name, ip string, set *appsv1.ReplicaSet, owned bool, created time.Time, ready bool, restartedAt string) *corev1.Pod {
		p := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Name:              name,
				Namespace:         agent.Namespace,
				Labels:            credentialProxySelector(agent),
				Annotations:       maps.Clone(dep.Spec.Template.Annotations),
				CreationTimestamp: metav1.NewTime(created),
			},
			Spec:   *dep.Spec.Template.Spec.DeepCopy(),
			Status: corev1.PodStatus{Phase: corev1.PodRunning, PodIP: ip},
		}
		delete(p.Annotations, kubectlRestartedAtAnnotation)
		if restartedAt != "" {
			p.Annotations[kubectlRestartedAtAnnotation] = restartedAt
		}
		if owned {
			p.OwnerReferences = []metav1.OwnerReference{{
				APIVersion: "apps/v1", Kind: "ReplicaSet", Name: set.Name, UID: set.UID, Controller: ptr.To(true),
			}}
		}
		if ready {
			p.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: corev1.ConditionTrue}}
		}
		if err := cl.Create(ctx, p); err != nil {
			t.Fatal(err)
		}
		return p
	}
	oldPod := pod(credentialProxyName(agent)+"-old-pod", "127.0.0.10", oldRS, true, time.Now().Add(-10*time.Minute), o.oldState == credentialProxyStateActive, "")
	newPod := pod(credentialProxyName(agent)+"-new-pod", "127.0.0.11", newRS, o.newOwned, time.Now(), o.newState == credentialProxyStateActive, o.newRestartedAt)

	r := &PlatformAgentReconciler{
		Client:              cl,
		APIReader:           cl,
		Scheme:              scheme,
		BrokerControlClient: &http.Client{Transport: rt, Timeout: 5 * time.Second},
	}
	return &handoffRollout{
		agent: agent, cl: cl, r: r, dep: dep,
		oldSrv: oldSrv, newSrv: newSrv, oldPod: oldPod, newPod: newPod, oldRS: oldRS, newRS: newRS,
		cleanup: func() { oldSrv.close(); newSrv.close() },
	}
}

// plantForeignEnv records what reportForeignTemplateFields finds after a
// `kubectl set env` on the broker: an env var only another manager owns.
func (h *handoffRollout) plantForeignEnv() {
	mem := h.r.foreignFieldMemoryFor(h.agent)
	mem.mu.Lock()
	defer mem.mu.Unlock()
	mem.remembered[client.ObjectKeyFromObject(h.dep)] = []foreignField{{
		path:     []string{"f:spec", "f:template", "f:spec", "f:containers", `k:{"name":"credential-proxy"}`, "f:env", `k:{"name":"MARKER"}`},
		managers: []string{"kubectl-set"},
	}}
}

// pass runs one handoff pass and returns what it held.
func (h *handoffRollout) pass(t *testing.T) string {
	t.Helper()
	ctx := withCredentialProxyHandoffHeld(context.Background())
	if _, err := h.r.reconcileCredentialProxyHandoff(ctx, h.agent, h.dep); err != nil {
		t.Fatalf("handoff: %v", err)
	}
	return credentialProxyHandoffHeldFrom(ctx).message()
}

// A rollout another manager started, with no field it added left on the
// template, is handed off: here the issue's revert, where the env var was
// removed again and the Deployment controller reused the original
// ReplicaSet at a new revision while the stray ReplicaSet's pod holds the
// active role. Both pods carry the same stamped hash, so only the
// ReplicaSet tells them apart. A ReplicaSet with the broker's labels and a
// higher revision that the Deployment doesn't control is not its newest.
func TestCredentialProxyHandoffFollowsTheNewestReplicaSet(t *testing.T) {
	t.Parallel()
	h := newHandoffRollout(t, handoffRolloutOpts{
		oldRevision: 2, newRevision: 3,
		oldState: credentialProxyStateActive, newState: credentialProxyStateStandby, newWarm: true,
		newOwned: true, lookalikeRevision: 9,
	})
	defer h.cleanup()

	if held := h.pass(t); held != "" {
		t.Fatalf("held = %q, want nothing held", held)
	}
	if got := h.oldSrv.currentState(); got != credentialProxyStateDrained {
		t.Fatalf("stray active pod state = %q, want drained", got)
	}
	if got := h.newSrv.currentState(); got != credentialProxyStateActive {
		t.Fatalf("newest ReplicaSet's pod state = %q, want active", got)
	}
}

// The planner's gate: an outside edit that leaves a field another manager
// added on the template (kubectl set env) is not handed off. The active pod
// keeps serving, the new one stays standby, and the pass says why.
func TestCredentialProxyHandoffHoldsARolloutCarryingForeignFields(t *testing.T) {
	t.Parallel()
	h := newHandoffRollout(t, handoffRolloutOpts{
		oldRevision: 1, newRevision: 2,
		oldState: credentialProxyStateActive, newState: credentialProxyStateStandby, newWarm: true,
		newOwned: true,
	})
	defer h.cleanup()
	h.plantForeignEnv()

	held := h.pass(t)
	if got := h.oldSrv.currentState(); got != credentialProxyStateActive {
		t.Fatalf("old pod state = %q, want active", got)
	}
	if got := h.newSrv.currentState(); got != credentialProxyStateStandby {
		t.Fatalf("new pod state = %q, want standby", got)
	}
	for _, call := range h.oldSrv.getCalls() {
		if strings.Contains(call, credentialProxyControlDrainPath) {
			t.Fatalf("old pod was drained: %v", h.oldSrv.getCalls())
		}
	}
	for _, want := range []string{h.dep.Name, "MARKER", `"kubectl-set"`, "keeps serving"} {
		if !strings.Contains(held, want) {
			t.Fatalf("held message %q lacks %q", held, want)
		}
	}

	// The status writers turn it into the condition.
	agent := h.agent.DeepCopy()
	setCredentialProxyHandoffHeldCondition(agent, held, true, metav1.Now())
	if !credentialProxyHandoffHeldConditionCurrent(agent, held, true) {
		t.Fatal("condition not current after it was set")
	}
	setCredentialProxyHandoffHeldCondition(agent, "", true, metav1.Now())
	if !credentialProxyHandoffHeldConditionCurrent(agent, "", true) {
		t.Fatal("a full pass that held nothing left the condition")
	}
}

// `kubectl rollout restart` changes only restartedAt, which the report
// never counts, so it is handed off. With a field another manager added
// already on the template it is handed off too, through restartedAt as
// before the gate: the field goes live with it, as with an operator change.
func TestCredentialProxyHandoffPromotesARolloutRestart(t *testing.T) {
	t.Parallel()
	for _, foreign := range []bool{false, true} {
		t.Run("foreign="+strconv.FormatBool(foreign), func(t *testing.T) {
			t.Parallel()
			h := newHandoffRollout(t, handoffRolloutOpts{
				oldRevision: 1, newRevision: 2,
				oldState: credentialProxyStateActive, newState: credentialProxyStateStandby, newWarm: true,
				newOwned: true, newRestartedAt: "2026-12-14T00:00:00Z",
			})
			defer h.cleanup()
			if foreign {
				h.plantForeignEnv()
			}
			if held := h.pass(t); held != "" {
				t.Fatalf("held = %q, want nothing held", held)
			}
			if got := h.newSrv.currentState(); got != credentialProxyStateActive {
				t.Fatalf("restarted pod state = %q, want active", got)
			}
			if got := h.oldSrv.currentState(); got != credentialProxyStateDrained {
				t.Fatalf("old pod state = %q, want drained", got)
			}
		})
	}
}

// Until the Deployment controller has observed the spec, its newest
// ReplicaSet may be the previous one, so the stamped hash decides, as before:
// both pods match it and the active one stays.
func TestCredentialProxyHandoffUsesTheHashUntilTheSpecIsObserved(t *testing.T) {
	t.Parallel()
	h := newHandoffRollout(t, handoffRolloutOpts{
		oldRevision: 1, newRevision: 2,
		oldState: credentialProxyStateActive, newState: credentialProxyStateStandby, newWarm: true,
		newOwned: true, unobserved: true,
	})
	defer h.cleanup()

	if held := h.pass(t); held != "" {
		t.Fatalf("held = %q, want nothing held", held)
	}
	if got := h.oldSrv.currentState(); got != credentialProxyStateActive {
		t.Fatalf("old pod state = %q, want active", got)
	}
	if got := h.newSrv.currentState(); got != credentialProxyStateStandby {
		t.Fatalf("new pod state = %q, want standby", got)
	}
}

// A pod that carries the broker's labels and template annotations but that
// no ReplicaSet of the Deployment controls is never the target, however new.
func TestCredentialProxyHandoffIgnoresAPodNoReplicaSetControls(t *testing.T) {
	t.Parallel()
	h := newHandoffRollout(t, handoffRolloutOpts{
		oldRevision: 2, newRevision: 1,
		oldState: credentialProxyStateActive, newState: credentialProxyStateStandby, newWarm: true,
		newOwned: false,
	})
	defer h.cleanup()

	h.pass(t)
	if got := h.oldSrv.currentState(); got != credentialProxyStateActive {
		t.Fatalf("current pod state = %q, want active", got)
	}
	if got := h.newSrv.currentState(); got != credentialProxyStateStandby {
		t.Fatalf("unowned pod state = %q, want standby", got)
	}
}

// Nothing is drained until the newest ReplicaSet's pod is warm.
func TestCredentialProxyHandoffWaitsForTheNewestPodToWarm(t *testing.T) {
	t.Parallel()
	h := newHandoffRollout(t, handoffRolloutOpts{
		oldRevision: 1, newRevision: 2,
		oldState: credentialProxyStateActive, newState: credentialProxyStateStandby, newWarm: false,
		newOwned: true,
	})
	defer h.cleanup()

	h.pass(t)
	if got := h.oldSrv.currentState(); got != credentialProxyStateActive {
		t.Fatalf("old pod state = %q, want active while the new pod warms", got)
	}
	h.newSrv.mu.Lock()
	h.newSrv.warm = true
	h.newSrv.mu.Unlock()
	h.pass(t)
	if got := h.newSrv.currentState(); got != credentialProxyStateActive {
		t.Fatalf("new pod state = %q, want active once warm", got)
	}
}

// The hold survives the active pod restarting in place as a standby: with
// both pods standby the newest-first tie-break would pick the held one. The
// old ReplicaSet's pod is activated again instead, and the pass still says
// the rollout is held.
func TestCredentialProxyHandoffHoldSurvivesTheActivePodRestarting(t *testing.T) {
	t.Parallel()
	h := newHandoffRollout(t, handoffRolloutOpts{
		oldRevision: 1, newRevision: 2,
		oldState: credentialProxyStateStandby, newState: credentialProxyStateStandby, newWarm: true,
		newOwned: true,
	})
	defer h.cleanup()
	h.plantForeignEnv()

	if held := h.pass(t); !strings.Contains(held, "MARKER") {
		t.Fatalf("held = %q, want the planted field named", held)
	}
	if got := h.newSrv.currentState(); got != credentialProxyStateStandby {
		t.Fatalf("held pod state = %q, want standby", got)
	}
	if got := h.oldSrv.currentState(); got != credentialProxyStateActive {
		t.Fatalf("old pod state = %q, want active again", got)
	}
}

// A held pod is not activated even when it is the only pod running, while
// the old ReplicaSet's replacement is still starting.
func TestCredentialProxyHandoffWaitsForTheOldReplicaSetsReplacement(t *testing.T) {
	t.Parallel()
	h := newHandoffRollout(t, handoffRolloutOpts{
		oldRevision: 1, newRevision: 2,
		oldState: credentialProxyStateStandby, newState: credentialProxyStateStandby, newWarm: true,
		newOwned: true,
	})
	defer h.cleanup()
	h.plantForeignEnv()
	h.oldPod.Status = corev1.PodStatus{Phase: corev1.PodPending}
	if err := h.cl.Status().Update(context.Background(), h.oldPod); err != nil {
		t.Fatal(err)
	}

	if held := h.pass(t); held == "" {
		t.Fatal("held = \"\", want the rollout held")
	}
	if got := h.newSrv.currentState(); got != credentialProxyStateStandby {
		t.Fatalf("held pod state = %q, want standby", got)
	}
}

// A held pod is not activated while the old ReplicaSet's pod is being
// deleted and its replacement isn't listed yet: a pod being deleted still
// counts as the other ReplicaSet's match.
func TestCredentialProxyHandoffHoldsWhileTheOldPodIsDeleted(t *testing.T) {
	t.Parallel()
	h := newHandoffRollout(t, handoffRolloutOpts{
		oldRevision: 1, newRevision: 2,
		oldState: credentialProxyStateActive, newState: credentialProxyStateStandby, newWarm: true,
		newOwned: true,
	})
	defer h.cleanup()
	h.plantForeignEnv()
	ctx := context.Background()
	h.oldPod.Finalizers = []string{"kubeagents.test/hold"}
	if err := h.cl.Update(ctx, h.oldPod); err != nil {
		t.Fatal(err)
	}
	if err := h.cl.Delete(ctx, h.oldPod); err != nil {
		t.Fatal(err)
	}

	if held := h.pass(t); held == "" {
		t.Fatal("held = \"\", want the rollout held")
	}
	if got := h.newSrv.currentState(); got != credentialProxyStateStandby {
		t.Fatalf("held pod state = %q, want standby", got)
	}
}

// The condition helpers: a held pass writes the message, a full pass that
// held nothing removes it, a parked pass leaves it, and a condition with
// another message is not current.
func TestCredentialProxyHandoffHeldConditionHelpers(t *testing.T) {
	t.Parallel()
	agent := &agentv1alpha1.PlatformAgent{ObjectMeta: metav1.ObjectMeta{Generation: 3}}
	now := metav1.Now()

	if !credentialProxyHandoffHeldConditionCurrent(agent, "", true) {
		t.Fatal("no condition, nothing held: want current")
	}
	if credentialProxyHandoffHeldConditionCurrent(agent, "held A", true) {
		t.Fatal("no condition, held: want not current")
	}
	setCredentialProxyHandoffHeldCondition(agent, "held A", true, now)
	if !credentialProxyHandoffHeldConditionCurrent(agent, "held A", true) {
		t.Fatal("written message: want current")
	}
	if credentialProxyHandoffHeldConditionCurrent(agent, "held B", true) {
		t.Fatal("another message: want not current")
	}
	agent.Generation = 4
	if credentialProxyHandoffHeldConditionCurrent(agent, "held A", true) {
		t.Fatal("condition from an older generation: want not current")
	}
	setCredentialProxyHandoffHeldCondition(agent, "held A", true, now)
	if !credentialProxyHandoffHeldConditionCurrent(agent, "", false) {
		t.Fatal("parked pass that held nothing: want current, the condition left as it stands")
	}
	setCredentialProxyHandoffHeldCondition(agent, "", false, now)
	if len(agent.Status.Conditions) != 1 {
		t.Fatal("parked pass removed the condition")
	}
	if credentialProxyHandoffHeldConditionCurrent(agent, "", true) {
		t.Fatal("full pass that held nothing with the condition set: want not current")
	}
	setCredentialProxyHandoffHeldCondition(agent, "", true, now)
	if len(agent.Status.Conditions) != 0 {
		t.Fatal("full pass that held nothing kept the condition")
	}
}

// A held pod that isn't running yet (Pending, no IP) still holds the
// rollout, and the pass says so: otherwise a full pass would remove the
// condition until the pod runs.
func TestCredentialProxyHandoffRecordsAHoldWhoseNewPodIsPending(t *testing.T) {
	t.Parallel()
	h := newHandoffRollout(t, handoffRolloutOpts{
		oldRevision: 1, newRevision: 2,
		oldState: credentialProxyStateActive, newState: credentialProxyStateStandby,
		newOwned: true,
	})
	defer h.cleanup()
	h.plantForeignEnv()
	h.newPod.Status = corev1.PodStatus{Phase: corev1.PodPending}
	if err := h.cl.Status().Update(context.Background(), h.newPod); err != nil {
		t.Fatal(err)
	}

	if held := h.pass(t); !strings.Contains(held, "MARKER") {
		t.Fatalf("held = %q, want the planted field named", held)
	}
	if got := h.oldSrv.currentState(); got != credentialProxyStateActive {
		t.Fatalf("old pod state = %q, want active", got)
	}
}
