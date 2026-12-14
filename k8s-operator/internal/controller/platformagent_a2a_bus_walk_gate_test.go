package controller

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// busWalkRig is a bus of replicas servers, settled, every pod Running, every
// server reporting version, the meta group formed with every server current,
// and every provisioned stream on R3 (R1 for one server) with every replica
// current.
type busWalkRig struct {
	*busStreamsRig
	version map[string]string
	streams map[string]map[string]a2aBusStreamCluster
}

func newBusWalkRig(t *testing.T, replicas int, version string) *busWalkRig {
	t.Helper()
	agent := busStreamsAgent(replicas)
	base := newBusStreamsRig(t, replicas, busStreamsJob(agent, busStreamsTestNow.Add(-30*time.Minute), batchv1.JobComplete))
	rig := &busWalkRig{busStreamsRig: base, version: map[string]string{}, streams: map[string]map[string]a2aBusStreamCluster{}}
	var pods []string
	for i := 0; i < replicas; i++ {
		pod := &corev1.Pod{}
		name := a2aNATSName(agent) + "-" + string(rune('0'+i))
		if err := base.cl.Get(context.Background(), types.NamespacedName{Namespace: agent.Namespace, Name: name}, pod); err != nil {
			t.Fatal(err)
		}
		pod.Status.Phase = corev1.PodRunning
		if err := base.cl.Status().Update(context.Background(), pod); err != nil {
			t.Fatal(err)
		}
		rig.version[name] = version
		pods = append(pods, name)
	}
	for _, s := range []string{"$G/TASKS", "$G/RESULTS"} {
		for _, server := range pods {
			if rig.streams[server] == nil {
				rig.streams[server] = map[string]a2aBusStreamCluster{}
			}
			c := a2aBusStreamCluster{Leader: pods[0]}
			for _, m := range pods {
				c.Members = append(c.Members, a2aBusStreamMember{Name: m, Current: true})
			}
			rig.streams[server][s] = c
		}
	}
	r := base.poller.r
	r.busVarz = func(_ context.Context, _ *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		return a2aBusVarz{Name: pod.Name, Version: rig.version[pod.Name]}, nil
	}
	if replicas > 1 {
		base.views(metaViews(pods[0], pods[2]))
	}
	r.busServerStreams = func(_ context.Context, _ *agentv1alpha1.PlatformAgent, pod string) (map[string]a2aBusStreamCluster, error) {
		s, ok := rig.streams[pod]
		if !ok {
			return nil, errors.New("unreadable")
		}
		return s, nil
	}
	rig.setStreamsPresent(metav1.ConditionTrue)
	return rig
}

func (rig *busWalkRig) setStreamsPresent(status metav1.ConditionStatus) {
	rig.t.Helper()
	agent := rig.agent()
	meta.SetStatusCondition(&agent.Status.Conditions, metav1.Condition{Type: busStreamsPresentConditionType, Status: status, Reason: "Test", Message: "test"})
	if err := rig.cl.Status().Update(context.Background(), agent); err != nil {
		rig.t.Fatal(err)
	}
}

func (rig *busWalkRig) sts() *appsv1.StatefulSet {
	rig.t.Helper()
	sts := &appsv1.StatefulSet{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats"}, sts); err != nil {
		rig.t.Fatal(err)
	}
	return sts
}

func (rig *busWalkRig) gate(hop string) a2aBusGateResult {
	rig.t.Helper()
	return rig.poller.r.readA2ABusWalkGate(context.Background(), rig.agent(), rig.sts(), mustBusVersion(rig.t, hop))
}

func TestTheGatePassesOnACurrentBusAtTheHop(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	if g := rig.gate("2.11.17"); !g.Pass || !g.Settled || g.Failed != "" {
		t.Fatalf("gate = %+v, want a pass", g)
	}
}

func TestTheGateFailsWhileAServerRunsAnotherVersion(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	rig.version["test-agent-a2a-nats-1"] = "2.10.29"
	g := rig.gate("2.11.17")
	if g.Pass || !strings.Contains(g.Failed, "test-agent-a2a-nats-1") || !strings.Contains(g.Failed, "2.10.29") {
		t.Fatalf("gate = %+v, want a failure naming nats-1 and 2.10.29", g)
	}
}

func TestTheGateFailsOnAnUnsettledBus(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	rig.setReady(2)
	if g := rig.gate("2.11.17"); g.Pass || g.Settled {
		t.Fatalf("gate = %+v, want a failure on an unsettled bus", g)
	}
}

func TestTheGateFailsWithAServerOutsideTheMetaGroup(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	rig.views(metaViews("test-agent-a2a-nats-0"))
	if g := rig.gate("2.11.17"); g.Pass || !strings.Contains(g.Failed, "test-agent-a2a-nats-2") {
		t.Fatalf("gate = %+v, want a failure naming the server outside", g)
	}
}

func TestTheGateFailsWhenAStreamReplicaIsNotCurrent(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	c := rig.streams["test-agent-a2a-nats-0"]["$G/TASKS"]
	c.Members[2].Current = false
	rig.streams["test-agent-a2a-nats-0"]["$G/TASKS"] = c
	if g := rig.gate("2.11.17"); g.Pass || !strings.Contains(g.Failed, "TASKS") {
		t.Fatalf("gate = %+v, want a failure naming TASKS", g)
	}
}

func TestTheGateFailsWhenAServersStreamsCantBeRead(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	delete(rig.streams, "test-agent-a2a-nats-0")
	if g := rig.gate("2.11.17"); g.Pass {
		t.Fatalf("gate = %+v, want a failure", g)
	}
}

func TestTheGateFailsWhileTheProvisionJobRuns(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	agent := rig.agent()
	running := busStreamsJob(agent, busStreamsTestNow, "")
	running.Name += "-rerun"
	if err := rig.cl.Create(context.Background(), running); err != nil {
		t.Fatal(err)
	}
	if g := rig.gate("2.11.17"); g.Pass || !strings.Contains(g.Failed, "provision") {
		t.Fatalf("gate = %+v, want a failure naming the provision Job", g)
	}
}

func TestTheGateOnAOneServerBusNeedsItsStreamsPresent(t *testing.T) {
	rig := newBusWalkRig(t, 1, "2.11.17")
	if g := rig.gate("2.11.17"); !g.Pass {
		t.Fatalf("gate = %+v, want a pass", g)
	}
	rig.setStreamsPresent(metav1.ConditionFalse)
	if g := rig.gate("2.11.17"); g.Pass || !strings.Contains(g.Failed, busStreamsPresentConditionType) {
		t.Fatalf("gate = %+v, want a failure naming %s", g, busStreamsPresentConditionType)
	}
}

// On a bus of more than one server, a read that decodes no streams at all
// (a renamed /jsz field, say) is no evidence the replicas are current: the
// gate fails closed (#8571).
func TestTheGateFailsWhenNoStreamIsSeen(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	for pod := range rig.streams {
		rig.streams[pod] = map[string]a2aBusStreamCluster{}
	}
	if g := rig.gate("2.11.17"); g.Pass || !strings.Contains(g.Failed, "no stream") {
		t.Fatalf("gate = %+v, want a failure saying no stream was seen", g)
	}
}

// And it needs the provisioned streams present, as the one-server path does.
func TestTheGateOnAMultiServerBusNeedsItsStreamsPresent(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	rig.setStreamsPresent(metav1.ConditionFalse)
	if g := rig.gate("2.11.17"); g.Pass || !strings.Contains(g.Failed, busStreamsPresentConditionType) {
		t.Fatalf("gate = %+v, want a failure naming %s", g, busStreamsPresentConditionType)
	}
}

// Without the exporter BusStreamsPresent stays Unknown; on a multi-server
// bus the gate judges streams from each server's /jsz, so Unknown doesn't
// hold it, while False (a stream the provision Job creates is missing) does.
func TestTheGateOnAMultiServerBusIgnoresAnUnknownStreamsPresent(t *testing.T) {
	rig := newBusWalkRig(t, 3, "2.11.17")
	rig.setStreamsPresent(metav1.ConditionUnknown)
	if g := rig.gate("2.11.17"); !g.Pass {
		t.Fatalf("gate = %+v, want a pass with BusStreamsPresent Unknown", g)
	}
	rig.setStreamsPresent(metav1.ConditionFalse)
	if g := rig.gate("2.11.17"); g.Pass || !strings.Contains(g.Failed, busStreamsPresentConditionType) {
		t.Fatalf("gate = %+v, want a failure naming %s", g, busStreamsPresentConditionType)
	}
}

// A one-server bus is judged by its server alone, so it still needs True.
func TestTheGateOnAOneServerBusNeedsStreamsPresentTrueNotUnknown(t *testing.T) {
	rig := newBusWalkRig(t, 1, "2.11.17")
	rig.setStreamsPresent(metav1.ConditionUnknown)
	if g := rig.gate("2.11.17"); g.Pass {
		t.Fatalf("gate = %+v, want a failure with BusStreamsPresent Unknown on one server", g)
	}
}
