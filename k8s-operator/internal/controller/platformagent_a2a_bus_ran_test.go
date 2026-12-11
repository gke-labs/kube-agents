package controller

import (
	"context"
	"encoding/json"
	"errors"
	"testing"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// ranRecord is the a2aBusRanAnnotation's version, "" when absent.
func (rig *walkRig) ranRecord() string {
	rig.t.Helper()
	raw, ok := rig.agent().Annotations[a2aBusRanAnnotation]
	if !ok {
		return ""
	}
	var rec a2aBusVersionRecord
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		return "unreadable"
	}
	return rec.Version.String()
}

func (rig *walkRig) setRan(v string) {
	rig.t.Helper()
	agent := rig.agent()
	if agent.Annotations == nil {
		agent.Annotations = map[string]string{}
	}
	agent.Annotations[a2aBusRanAnnotation] = recJSON(v)
	if err := rig.cl.Update(context.Background(), agent); err != nil {
		rig.t.Fatal(err)
	}
}

// A pin set to a newer version and reverted before any server moved leaves
// a record no server ran: it goes back to what the servers run, and the bus
// isn't held (#9227, shape 1).
func TestAPinRevertedBeforeAnyServerMovedLowersTheRecord(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", defaultA2ANATSImage, recJSON("2.14.10"))
	t.Setenv(a2aNATSImageEnvVar, "nats:2.15.0-alpine")
	if g := rig.reconcile(); g.image != "nats:2.15.0-alpine" {
		t.Fatalf("guard = %+v; want the 2.15.0 pin applied", g)
	}
	if got := rig.record(); got != "2.15.0" {
		t.Fatalf("record %s after the pin, want 2.15.0", got)
	}
	if got := rig.ranRecord(); got != "2.14.10" {
		t.Fatalf("ran %q after the pin, want 2.14.10: no server reported 2.15.0", got)
	}
	t.Setenv(a2aNATSImageEnvVar, "")
	g := rig.reconcile()
	if g.image != defaultA2ANATSImage || g.message != "" {
		t.Fatalf("guard = %+v after the revert; want the operator's image, not held", g)
	}
	if got := rig.record(); got != "2.14.10" {
		t.Fatalf("record %s after the revert, want 2.14.10, what every server runs", got)
	}
}

// A tag that doesn't name its binary: the roll is done, every server reports
// 2.14.10 under a 2.16.0 tag, so 2.16.0 never ran. With the pin gone, the
// record goes back and the operator's image applies (#9227, shape 2).
func TestATagThatLiedIsNotHeldAsRunOnceThePinGoes(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", "registry.example/nats:2.16.0", recJSON("2.16.0"))
	rig.setRan("2.14.10")
	g := rig.reconcile()
	if g.image != defaultA2ANATSImage || g.message != "" {
		t.Fatalf("guard = %+v; want the operator's image, not held over a version no server ran", g)
	}
	if got := rig.record(); got != "2.14.10" {
		t.Fatalf("record %s, want 2.14.10", got)
	}
}

// Mid-roll a server doesn't answer: nothing shows the recorded version
// didn't run, so the record stands.
func TestAnUnreadServerKeepsTheRecord(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", "nats:2.15.0-alpine", recJSON("2.15.0"))
	rig.setRan("2.14.10")
	r := rig.poller.r
	inner := r.busVarz
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		if pod.Name == "test-agent-a2a-nats-2" {
			return a2aBusVarz{}, errors.New("connection refused")
		}
		return inner(ctx, a, pod)
	}
	rig.reconcile()
	if got := rig.record(); got != "2.15.0" {
		t.Fatalf("record %s with a server unread, want 2.15.0 kept", got)
	}
}

// A server that reported 2.15.0 and was recreated on 2.14.10 ran 2.15.0 on
// the stores: ran says so, and the record isn't lowered though every server
// now answers 2.14.10.
func TestAVersionThatRanOnceIsNeverLowered(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", "nats:2.15.0-alpine", recJSON("2.15.0"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	rig.reconcile()
	if got := rig.ranRecord(); got != "2.15.0" {
		t.Fatalf("ran %q after a server reported 2.15.0, want 2.15.0", got)
	}
	rig.version["test-agent-a2a-nats-2"] = "2.14.10"
	rig.reconcile()
	if got := rig.record(); got != "2.15.0" {
		t.Fatalf("record %s after 2.15.0 ran and the pod came back on 2.14.10, want 2.15.0", got)
	}
}

// No ran annotation (state an earlier operator wrote): it's seeded from the
// record, so a record that was already stranded stays where it is.
func TestNoRanAnnotationIsSeededFromTheRecord(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", "nats:2.15.0-alpine", recJSON("2.15.0"))
	rig.reconcile()
	if got := rig.ranRecord(); got != "2.15.0" {
		t.Fatalf("ran %q, want seeded from the record, 2.15.0", got)
	}
	if got := rig.record(); got != "2.15.0" {
		t.Fatalf("record %s, want 2.15.0 kept: a record stranded before ran existed isn't lowered", got)
	}
}

// A ran value set down by hand can't take the record below what a server
// runs now: ran is raised from the servers first.
func TestARanEditedDownCantLowerTheRecordBelowARunningServer(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", "nats:2.15.0-alpine", recJSON("2.15.0"))
	rig.version["test-agent-a2a-nats-2"] = "2.15.0"
	rig.setRan("2.10.0")
	rig.reconcile()
	if got := rig.record(); got != "2.15.0" {
		t.Fatalf("record %s with a server on 2.15.0 and ran set to 2.10.0, want 2.15.0", got)
	}
	if got := rig.ranRecord(); got != "2.15.0" {
		t.Fatalf("ran %q, want raised back to 2.15.0 from the server", got)
	}
}

// A walk's step records its version before the roll; with no server moved
// yet, that record stands, since the operator still targets it.
func TestAWalkStepsRecordIsntLoweredBeforeItsRoll(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	stepped := false
	for i := 0; i < 6 && !stepped; i++ {
		stepped = rig.reconcile().image == busWalkImage21215
	}
	if !stepped || rig.record() != "2.12.15" {
		t.Fatalf("walk didn't step to 2.12.15 (record %s)", rig.record())
	}
	for i := 0; i < 3; i++ {
		rig.reconcile()
		if got := rig.record(); got != "2.12.15" {
			t.Fatalf("record %s on pass %d with no server moved yet, want the step's 2.12.15 kept", got, i)
		}
	}
}

// A lowering that would leave a newer image in the StatefulSet isn't made:
// with the operator's image now below what ran, the guard keeps the 2.15.0
// image in the spec, so the record stays at 2.15.0 for the roll of it.
func TestARecordIsntLoweredUnderANewerImageTheSpecKeeps(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", "nats:2.15.0-alpine", recJSON("2.15.0"))
	rig.setRan("2.14.10")
	t.Setenv(a2aNATSImageEnvVar, "nats:2.12.15-alpine")
	g := rig.reconcile()
	if g.image != "nats:2.15.0-alpine" {
		t.Fatalf("guard = %+v; want the 2.15.0 image kept in the spec", g)
	}
	if got := rig.record(); got != "2.15.0" {
		t.Fatalf("record %s with the spec kept on 2.15.0, want 2.15.0", got)
	}
}
