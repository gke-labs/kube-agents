package controller

import (
	"context"
	"strconv"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// #8095: the raise needs nats-server 2.12 or later, read the way /varz
// reports it. A 2.12 pre-release and anything that doesn't parse stay
// closed.
func TestNATSVersionAtLeastOpensOnlyAt212(t *testing.T) {
	for v, want := range map[string]bool{
		"2.12.0":       true,
		"2.12.1":       true,
		"v2.12.3":      true,
		"2.13.0":       true,
		"3.0.0":        true,
		"2.12.1-RC.1":  true,
		"2.12.0+build": true,
		"2.12.0-RC.1":  false,
		"2.11.9":       false,
		"2.10.22":      false,
		"1.99.0":       false,
		"2.12":         false,
		"":             false,
		"2.x.0":        false,
		"garbage":      false,
	} {
		if got := natsVersionAtLeast(v, tasksRaiseMinMajor, tasksRaiseMinMinor); got != want {
			t.Errorf("natsVersionAtLeast(%q) = %v, want %v", v, got, want)
		}
	}
}

// #8095: the gate opens only on a settled bus, every server on 2.12 or
// later, and no migration that still owns TASKS.
func TestTheTasksRaiseVerdict(t *testing.T) {
	every := func(n int, v string) map[int]string {
		m := map[int]string{}
		for i := range n {
			m[i] = v
		}
		return m
	}
	mixed := every(3, "2.12.1")
	mixed[1] = "2.10.22"
	partial := every(3, "2.12.1")
	delete(partial, 2)
	for _, tc := range []struct {
		name string
		in   tasksRaiseInputs
		open bool
		why  string
	}{
		{"one server on 2.12", tasksRaiseInputs{settled: true, servers: 1, versions: every(1, "2.12.0")}, true, ""},
		{"three servers on 2.12", tasksRaiseInputs{settled: true, servers: 3, versions: every(3, "2.12.1")}, true, ""},
		{"one server below", tasksRaiseInputs{settled: true, servers: 3, versions: mixed}, false, "server 1 (2.10.22) runs below nats-server 2.12"},
		{"a server unread", tasksRaiseInputs{settled: true, servers: 3, versions: partial}, false, "no version read from server 2"},
		{"empty version", tasksRaiseInputs{settled: true, servers: 1, versions: every(1, "")}, false, "no version read from server 0"},
		{"not settled", tasksRaiseInputs{servers: 3, versions: every(3, "2.12.1")}, false, "not at rest"},
		{"no servers", tasksRaiseInputs{settled: true}, false, "no servers"},
		{"migration running", tasksRaiseInputs{settled: true, servers: 3, versions: every(3, "2.12.1"),
			run: &agentv1alpha1.BusMigrationStatus{Phase: string(busMigrationFreezing)}}, false, "under way"},
		{"migration failed, waiting", tasksRaiseInputs{settled: true, servers: 3, versions: every(3, "2.12.1"),
			run: &agentv1alpha1.BusMigrationStatus{Phase: string(busMigrationFailed)}}, false, "waits for a person"},
		{"migration failed, given up", tasksRaiseInputs{settled: true, servers: 3, versions: every(3, "2.12.1"),
			run: &agentv1alpha1.BusMigrationStatus{Phase: string(busMigrationFailed), GivenUp: true}}, true, ""},
		{"migration done", tasksRaiseInputs{settled: true, servers: 3, versions: every(3, "2.12.1"),
			run: &agentv1alpha1.BusMigrationStatus{Phase: string(busMigrationDone)}}, true, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			open, why := tasksRaiseVerdict(tc.in)
			if open != tc.open || !strings.Contains(why, tc.why) || (tc.open && why != "") {
				t.Fatalf("tasksRaiseVerdict = (%v, %q), want (%v, containing %q)", open, why, tc.open, tc.why)
			}
		})
	}
}

// tasksRaiseFixture is a three-server bus at rest that agent controls, its
// pods on the current revision, with versions answered by busVarz.
func tasksRaiseFixture(t *testing.T, versions map[string]string, mutate ...func(*appsv1.StatefulSet, []*corev1.Pod)) (*PlatformAgentReconciler, *agentv1alpha1.PlatformAgent) {
	t.Helper()
	agent := a2aTestAgentWithBusReplicas(3)
	agent.UID = "agent-uid"
	agent.Status.BusReplicas = 3
	sts := buildA2ANATSStatefulSet(agent, "h1")
	sts.UID = "sts-uid"
	sts.Generation = 1
	sts.OwnerReferences = []metav1.OwnerReference{{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: agent.Name, UID: agent.UID, Controller: ptr.To(true)}}
	sts.Status = appsv1.StatefulSetStatus{ObservedGeneration: 1, Replicas: 3, ReadyReplicas: 3, UpdatedReplicas: 3, CurrentRevision: "rev-1", UpdateRevision: "rev-1"}
	var pods []*corev1.Pod
	for i := range 3 {
		pods = append(pods, &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
			Name: sts.Name + "-" + strconv.Itoa(i), Namespace: agent.Namespace, UID: types.UID("pod-uid-" + strconv.Itoa(i)),
			Labels:          map[string]string{appsv1.ControllerRevisionHashLabelKey: "rev-1"},
			OwnerReferences: []metav1.OwnerReference{{APIVersion: "apps/v1", Kind: "StatefulSet", Name: sts.Name, UID: sts.UID, Controller: ptr.To(true)}},
		}})
	}
	for _, m := range mutate {
		m(sts, pods)
	}
	objs := []client.Object{agent, sts}
	for _, p := range pods {
		objs = append(objs, p)
	}
	cl := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(objs...).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: setupScheme()}
	v := map[string]a2aBusVarz{}
	for name, ver := range versions {
		v[sts.Name+"-"+name] = a2aBusVarz{Start: t0, Loaded: t0, Version: ver}
	}
	r.busVarz = varzOf(v)
	return r, agent
}

// #8095: the gate reads each server's own /varz version by ordinal. A pod
// on an old revision, or one the StatefulSet doesn't control, gives no
// version, so the gate stays closed until it is replaced.
func TestTheTasksRaiseGateReadsEveryServer(t *testing.T) {
	all := map[string]string{"0": "2.12.1", "1": "2.12.1", "2": "2.12.1"}
	for _, tc := range []struct {
		name     string
		versions map[string]string
		mutate   func(*appsv1.StatefulSet, []*corev1.Pod)
		open     bool
		why      string
	}{
		{"every server on 2.12", all, nil, true, ""},
		{"one server on 2.10", map[string]string{"0": "2.12.1", "1": "2.10.22", "2": "2.12.1"}, nil, false, "server 1 (2.10.22)"},
		{"a pod on an old revision", all, func(_ *appsv1.StatefulSet, pods []*corev1.Pod) {
			pods[2].Labels[appsv1.ControllerRevisionHashLabelKey] = "rev-0"
		}, false, "no version read from server 2"},
		{"a pod another owner controls", all, func(_ *appsv1.StatefulSet, pods []*corev1.Pod) {
			pods[0].OwnerReferences[0].UID = "other"
		}, false, "no version read from server 0"},
		{"the bus is rolling", all, func(sts *appsv1.StatefulSet, _ []*corev1.Pod) {
			sts.Status.UpdateRevision = "rev-2"
		}, false, "not at rest"},
		{"another CR's StatefulSet", all, func(sts *appsv1.StatefulSet, _ []*corev1.Pod) {
			sts.OwnerReferences[0].UID = "other"
		}, false, "not at rest"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var mutate []func(*appsv1.StatefulSet, []*corev1.Pod)
			if tc.mutate != nil {
				mutate = append(mutate, tc.mutate)
			}
			r, agent := tasksRaiseFixture(t, tc.versions, mutate...)
			open, why, err := r.tasksRaiseGate(context.Background(), agent)
			if err != nil {
				t.Fatal(err)
			}
			if open != tc.open || !strings.Contains(why, tc.why) {
				t.Fatalf("tasksRaiseGate = (%v, %q), want (%v, containing %q)", open, why, tc.open, tc.why)
			}
		})
	}
}

// #8095: a server that doesn't answer /varz, or answers as another server,
// gives no version.
func TestTheTasksRaiseGateNeedsEachServersOwnAnswer(t *testing.T) {
	r, agent := tasksRaiseFixture(t, map[string]string{"0": "2.12.1", "1": "2.12.1", "2": "2.12.1"})
	name := a2aNATSName(agent)
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		out := a2aBusVarz{Name: pod.Name, Start: t0, Loaded: t0, Version: "2.12.1"}
		if pod.Name == name+"-1" {
			out.Name = name + "-0"
		}
		return out, nil
	}
	open, why, err := r.tasksRaiseGate(context.Background(), agent)
	if err != nil {
		t.Fatal(err)
	}
	if open || !strings.Contains(why, "no version read from server 1") {
		t.Fatalf("tasksRaiseGate = (%v, %q), want closed on server 1", open, why)
	}
	r.busVarz = varzOf(map[string]a2aBusVarz{
		name + "-0": {Start: t0, Loaded: t0, Version: "2.12.1"},
		name + "-1": {Start: t0, Loaded: t0, Version: "2.12.1"},
	}, name+"-2")
	open, why, _ = r.tasksRaiseGate(context.Background(), agent)
	if open || !strings.Contains(why, "server 2") {
		t.Fatalf("tasksRaiseGate = (%v, %q), want closed on server 2", open, why)
	}
}
