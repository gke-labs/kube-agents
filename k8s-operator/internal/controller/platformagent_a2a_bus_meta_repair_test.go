package controller

import (
	"context"
	"encoding/json"
	"errors"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The guarded one-time restart of a server left outside a provisioned bus's
// meta group (#7907 part 3). Each test starts from a bus where every guard
// holds and changes one thing.

const repairStray = "test-agent-a2a-nats-2"

// strayViews is the three-server bus with nats-2 outside at the given lag.
func strayViews(lag uint64) []a2aBusServerView {
	v := metaViews("test-agent-a2a-nats-0")
	for i := range v[1].Replicas {
		if v[1].Replicas[i].Name == repairStray {
			v[1].Replicas[i].Lag = lag
		}
	}
	return v
}

// healthyStreams is what each server reports of the streams it hosts: two
// R3 streams with every replica current, so the other two hold each one's
// quorum without nats-2.
func healthyStreams(pod string) map[string]a2aBusStreamCluster {
	members := []a2aBusStreamMember{
		{Name: "test-agent-a2a-nats-0", Current: true},
		{Name: "test-agent-a2a-nats-1", Current: true},
		{Name: repairStray, Current: false},
	}
	c := a2aBusStreamCluster{Leader: "test-agent-a2a-nats-1", Members: members}
	if pod != "test-agent-a2a-nats-1" && pod != repairStray {
		// A follower's own report, which the check doesn't rely on.
		c = a2aBusStreamCluster{Leader: "test-agent-a2a-nats-1", Members: []a2aBusStreamMember{{Name: "test-agent-a2a-nats-1", Current: true}}}
	}
	return map[string]a2aBusStreamCluster{"$G/TASKS": c, "$G/KV_session-state": c}
}

func newBusRepairRig(t *testing.T) *busStreamsRig {
	t.Helper()
	rig := newBusMetaRig(t, 3)
	rig.streams(healthyStreams)
	return rig
}

func (rig *busStreamsRig) streams(f func(pod string) map[string]a2aBusStreamCluster) {
	rig.poller.r.busServerStreams = func(_ context.Context, _ *agentv1alpha1.PlatformAgent, pod string) (map[string]a2aBusStreamCluster, error) {
		return f(pod), nil
	}
}

// twoPollsOutside has nats-2 outside on two polls, its lag rising, which
// names it and makes it a repair candidate on the second.
func (rig *busStreamsRig) twoPollsOutside() {
	rig.t.Helper()
	rig.views(strayViews(100))
	rig.poll()
	rig.views(strayViews(200))
	rig.poll()
}

func (rig *busStreamsRig) strayDeleted() int {
	n := 0
	for _, name := range rig.deleted {
		if name == repairStray {
			n++
		}
	}
	return n
}

func (rig *busStreamsRig) repairRecord() map[string]a2aBusMetaRepair {
	rig.t.Helper()
	sts := &appsv1.StatefulSet{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats"}, sts); err != nil {
		rig.t.Fatal(err)
	}
	rec, _ := readA2ABusMetaRepairs(sts)
	return rec
}

func TestTheRepairRestartsTheStrayOnceThenLeavesItForAPerson(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.twoPollsOutside()
	if n := rig.strayDeleted(); n != 1 {
		t.Fatalf("stray deleted %d times, want once", n)
	}
	rec, ok := rig.repairRecord()[repairStray]
	if !ok || rec.Revision != "r1" {
		t.Fatalf("repair record %+v, want the stray at revision r1", rig.repairRecord())
	}
	if ev := strings.Join(rig.events(), "\n"); !strings.Contains(ev, a2aBusMetaRepairedReason) || !strings.Contains(ev, repairStray) {
		t.Errorf("events %q, want a %s Warning naming the stray", ev, a2aBusMetaRepairedReason)
	}
	if c := rig.metaCondition(); c != nil && strings.Contains(c.Message, "delete pod") {
		t.Errorf("message advises a delete on the poll the operator restarted it: %s", c.Message)
	}
	// Still outside afterwards: named, and left for a person.
	rig.views(strayViews(300))
	rig.poll()
	rig.poll()
	if n := rig.strayDeleted(); n != 1 {
		t.Fatalf("stray deleted %d times after its one restart, want once", n)
	}
	if c := rig.metaCondition(); c == nil || !strings.Contains(c.Message, "left for a person") {
		t.Fatalf("condition %+v, want it left for a person", c)
	} else if strings.Contains(c.Message, "delete pod") {
		t.Errorf("message advises a second delete after the operator's own restart: %s", c.Message)
	}
}

// refused is the common check: no delete, and the condition and an Event
// name the guard that refused.
func refused(t *testing.T, rig *busStreamsRig, guard string) {
	t.Helper()
	if n := rig.strayDeleted(); n != 0 {
		t.Fatalf("stray deleted %d times, want none (guard %q)", n, guard)
	}
	if c := rig.metaCondition(); c == nil || !strings.Contains(c.Message, guard) {
		t.Fatalf("condition %+v, want its message to name the guard %q", c, guard)
	} else if strings.Contains(c.Message, "delete pod") {
		t.Errorf("message advises a delete the operator just refused (guard %q): %s", guard, c.Message)
	}
	if ev := strings.Join(rig.events(), "\n"); !strings.Contains(ev, a2aBusMetaRepairHeldReason) || !strings.Contains(ev, guard) {
		t.Errorf("events %q, want a %s Event naming %q", ev, a2aBusMetaRepairHeldReason, guard)
	}
}

func TestTheRepairNeedsExactlyOneServerOutside(t *testing.T) {
	rig := newBusRepairRig(t)
	both := metaViews()
	rig.views(both)
	rig.poll()
	rig.poll()
	refused(t, rig, a2aBusRepairGuardOneOutside)
}

func TestTheRepairWaitsWhileTheStrayCatchesUp(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.views(strayViews(200))
	rig.poll()
	rig.views(strayViews(100))
	rig.poll()
	refused(t, rig, a2aBusRepairGuardLagFalling)
}

func TestTheRepairWaitsForAReload(t *testing.T) {
	agent := busStreamsAgent(3)
	config := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: a2aNATSConfigSecretName(agent), Namespace: agent.Namespace,
		Annotations: map[string]string{a2aBusReloadRequestedAnnotation: "2026-12-03T00:00:00Z"}}}
	rig := newBusMetaRig(t, 3)
	if err := rig.cl.Create(context.Background(), config); err != nil {
		t.Fatal(err)
	}
	rig.streams(healthyStreams)
	rig.twoPollsOutside()
	refused(t, rig, a2aBusRepairGuardReload)
}

func TestTheRepairWaitsWhileABusMigrationHolds(t *testing.T) {
	rig := newBusRepairRig(t)
	agent := rig.agent()
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Leg: string(busMigrationGrow), RunID: "3-1", Phase: string(busMigrationSnapshot)}
	if err := rig.cl.Status().Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	rig.twoPollsOutside()
	if n := rig.strayDeleted(); n != 0 {
		t.Fatalf("stray deleted %d times during a migration, want none", n)
	}
}

func TestTheRepairNeedsEveryStreamToKeepItsQuorum(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.streams(func(pod string) map[string]a2aBusStreamCluster {
		m := healthyStreams(pod)
		if pod == repairStray {
			// An R1 stream on the stray alone: the other servers don't
			// report it, so it has no quorum without the stray.
			m["$G/KV_lonely"] = a2aBusStreamCluster{Leader: repairStray, Members: []a2aBusStreamMember{{Name: repairStray, Current: true}}}
		}
		return m
	})
	rig.twoPollsOutside()
	refused(t, rig, a2aBusRepairGuardStreamQuorum)
}

func TestTheRepairIsOncePerServerPerRevisionAndDay(t *testing.T) {
	for name, tc := range map[string]struct {
		rec  a2aBusMetaRepair
		want bool // restart allowed
	}{
		"same revision, long ago":    {a2aBusMetaRepair{Revision: "r1", At: busStreamsTestNow.Add(-48 * time.Hour).Unix()}, false},
		"other revision, within 24h": {a2aBusMetaRepair{Revision: "r0", At: busStreamsTestNow.Add(-time.Hour).Unix()}, false},
		"other revision, past 24h":   {a2aBusMetaRepair{Revision: "r0", At: busStreamsTestNow.Add(-25 * time.Hour).Unix()}, true},
	} {
		t.Run(name, func(t *testing.T) {
			rig := newBusRepairRig(t)
			sts := &appsv1.StatefulSet{}
			if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats"}, sts); err != nil {
				t.Fatal(err)
			}
			raw, _ := json.Marshal(map[string]a2aBusMetaRepair{repairStray: tc.rec})
			sts.Annotations = map[string]string{a2aBusMetaRepairAnnotation: string(raw)}
			if err := rig.cl.Update(context.Background(), sts); err != nil {
				t.Fatal(err)
			}
			rig.twoPollsOutside()
			if got := rig.strayDeleted() == 1; got != tc.want {
				t.Fatalf("restarted = %v, want %v", got, tc.want)
			}
			if !tc.want {
				refused(t, rig, a2aBusRepairGuardOnce)
			}
		})
	}
}

// The record is written before the delete: a delete that fails leaves the
// record, so no later poll restarts the server a second time.
func TestTheRecordIsWrittenBeforeTheDelete(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.podDeleteErr = errString("the API server refused the delete")
	rig.twoPollsOutside()
	if _, ok := rig.repairRecord()[repairStray]; !ok {
		t.Fatal("no repair record after a failed delete: the record must come first")
	}
	rig.podDeleteErr = nil
	rig.views(strayViews(300))
	rig.poll()
	if n := rig.strayDeleted(); n != 0 {
		t.Fatalf("stray deleted %d times after the recorded attempt, want none", n)
	}
}

// The record lives on the StatefulSet, so an operator restart (a fresh
// poller with no memory) doesn't restart the server again.
func TestTheRecordSurvivesAnOperatorRestart(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.twoPollsOutside()
	if n := rig.strayDeleted(); n != 1 {
		t.Fatalf("setup: stray deleted %d times, want once", n)
	}
	rig.poller.streaks = map[types.UID]*busStreamStreak{}
	rig.twoPollsOutside()
	if n := rig.strayDeleted(); n != 1 {
		t.Fatalf("stray deleted %d times across an operator restart, want once", n)
	}
}

// The repair's own roll guard: busSettled already keeps a rolling bus from
// reaching it, and the guard holds anyway, for every sign of a roll.
func TestTheRepairNeverRunsDuringARoll(t *testing.T) {
	base := func() a2aBusRepairInputs {
		agent := busStreamsAgent(3)
		return a2aBusRepairInputs{
			verdict: a2aBusMetaVerdict{Known: true, Leader: "test-agent-a2a-nats-1", Outside: []string{repairStray}},
			sts:     busStreamsStatefulSet(agent, 3, 3), lagNow: 200, lagPrev: 100, havePrev: true,
			record: map[string]a2aBusMetaRepair{}, recordOK: true, haveNow: true, now: busStreamsTestNow,
		}
	}
	if got := a2aBusRepairRefusal(base()); got != "" {
		t.Fatalf("a settled bus is refused: %q", got)
	}
	for name, mutate := range map[string]func(*appsv1.StatefulSet){
		"revisions differ":      func(s *appsv1.StatefulSet) { s.Status.UpdateRevision = "r2" },
		"a replica not ready":   func(s *appsv1.StatefulSet) { s.Status.ReadyReplicas = 2 },
		"a replica not updated": func(s *appsv1.StatefulSet) { s.Status.UpdatedReplicas = 2 },
		"generation not seen":   func(s *appsv1.StatefulSet) { s.Generation = 3 },
	} {
		in := base()
		mutate(in.sts)
		if got := a2aBusRepairRefusal(in); got != a2aBusRepairGuardRoll {
			t.Errorf("%s: refusal %q, want %q", name, got, a2aBusRepairGuardRoll)
		}
	}
}

// nats-server names a peer it can't resolve "Server name unknown at this time
// (peerID: …)". Such a member is never counted towards a quorum without the
// stray, and its presence refuses: it may be the stray itself.
func TestAnUnnamedReplicaDoesNotCountTowardsQuorum(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.streams(func(pod string) map[string]a2aBusStreamCluster {
		c := a2aBusStreamCluster{Leader: "test-agent-a2a-nats-1", Members: []a2aBusStreamMember{
			{Name: "test-agent-a2a-nats-1", Current: true},
			{Name: "test-agent-a2a-nats-0", Current: false},
			{Name: "Server name unknown at this time (peerID: abc123)", Current: true},
		}}
		return map[string]a2aBusStreamCluster{"$G/TASKS": c}
	})
	rig.twoPollsOutside()
	refused(t, rig, a2aBusRepairGuardStreamQuorum)
}

// The record's patch carries the StatefulSet's resourceVersion: a roll the
// reconciler started since the read fails it, so nothing is recorded or
// deleted on a stale "no roll".
func TestTheRecordPatchIsOptimisticallyLocked(t *testing.T) {
	rig := newBusRepairRig(t)
	var stsPatch string
	rig.onPatch = func(obj string, data []byte) {
		if obj == "test-agent-a2a-nats" {
			stsPatch = string(data)
		}
	}
	rig.twoPollsOutside()
	if !strings.Contains(stsPatch, `"resourceVersion"`) {
		t.Fatalf("the record patch %s carries no resourceVersion", stsPatch)
	}
}

// A record the operator can't read refuses, rather than reading as no record
// and allowing another restart.
func TestAMalformedRecordRefuses(t *testing.T) {
	rig := newBusRepairRig(t)
	sts := &appsv1.StatefulSet{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats"}, sts); err != nil {
		t.Fatal(err)
	}
	sts.Annotations = map[string]string{a2aBusMetaRepairAnnotation: "{not json"}
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		t.Fatal(err)
	}
	rig.twoPollsOutside()
	refused(t, rig, a2aBusRepairGuardRecordUnreadable)
}

// The restart's Warning goes out once the delete has: a delete that fails
// reports no restart.
func TestAFailedDeleteReportsNoRestart(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.podDeleteErr = errString("the API server refused the delete")
	rig.twoPollsOutside()
	if ev := strings.Join(rig.events(), "\n"); strings.Contains(ev, a2aBusMetaRepairedReason) {
		t.Fatalf("events %q report a restart whose delete failed", ev)
	}
}

// A stray the leader doesn't list at all has no lag to compare; absent on two
// polls in a row, it isn't catching up, and the restart may go ahead.
func TestAStrayTheLeaderDoesntListCanBeRestarted(t *testing.T) {
	rig := newBusRepairRig(t)
	unlisted := metaViews("test-agent-a2a-nats-0")
	unlisted[1].Replicas = unlisted[1].Replicas[:1] // nats-0 only
	rig.views(unlisted)
	rig.poll()
	rig.poll()
	if n := rig.strayDeleted(); n != 1 {
		t.Fatalf("stray deleted %d times, want once: absent from the leader's list on two polls isn't catching up", n)
	}
}

// A stream the stray leads is judged from the stray's own report, which an
// outside server can't be trusted for: it refuses.
func TestAStreamTheStrayLeadsRefuses(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.streams(func(pod string) map[string]a2aBusStreamCluster {
		m := healthyStreams(pod)
		led := a2aBusStreamCluster{Leader: repairStray, Members: []a2aBusStreamMember{
			{Name: repairStray, Current: true},
			{Name: "test-agent-a2a-nats-0", Current: true},
			{Name: "test-agent-a2a-nats-1", Current: true},
		}}
		m["$G/KV_led"] = led
		return m
	})
	rig.twoPollsOutside()
	refused(t, rig, a2aBusRepairGuardStreamQuorum)
}

// A stream's leader is the server whose own report names itself leader, never
// whichever view map order meets first: the stray, cut off from the group,
// often holds a stale view of who leads. The verdict is the same on every poll.
func TestAStaleStrayViewDoesNotDecideTheLeader(t *testing.T) {
	members := []a2aBusStreamMember{{Name: "s0", Current: true}, {Name: "s1", Current: true}, {Name: "s2", Current: false}}
	servers := map[string]bool{"s0": true, "s1": true, "s2": true}
	byServer := map[string]map[string]a2aBusStreamCluster{
		"s0": {"TASKS": {Leader: "s0", Members: members}},
		"s1": {"TASKS": {Leader: "s0", Members: members}},
		"s2": {"TASKS": {Leader: "s2", Members: members}}, // the stray's stale view
	}
	for i := 0; i < 200; i++ {
		if !a2aBusStreamsKeepQuorum("s2", servers, byServer) {
			t.Fatalf("poll %d: refused, though s0 leads TASKS by its own report and s0, s1 are a current majority", i)
		}
	}
	// No server claiming leadership by its own report: refused, every time.
	noLeader := map[string]map[string]a2aBusStreamCluster{
		"s0": {"TASKS": {Leader: "s1", Members: members}},
		"s1": {"TASKS": {Leader: "s0", Members: members}},
		"s2": {"TASKS": {Leader: "s2", Members: members}},
	}
	for i := 0; i < 50; i++ {
		if a2aBusStreamsKeepQuorum("s2", servers, noLeader) {
			t.Fatalf("poll %d: allowed with no server leading TASKS by its own report", i)
		}
	}
}

// A delete that failed may still have happened, so it isn't retried (no
// second restart), but it isn't reported as a restart either: the message
// says the delete failed, then and on later polls, and no Warning says the
// server was restarted.
func TestAFailedDeleteIsReportedAsFailedNotAsARestart(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.podDeleteErr = errString("the API server refused the delete")
	rig.twoPollsOutside()
	c := rig.metaCondition()
	if c == nil || !strings.Contains(c.Message, "delete failed") || strings.Contains(c.Message, "restarted it once at") {
		t.Fatalf("condition %+v, want it to say the delete failed and not that the server was restarted", c)
	}
	if ev := strings.Join(rig.events(), "\n"); strings.Contains(ev, a2aBusMetaRepairedReason) {
		t.Errorf("events %q report a restart whose delete failed", ev)
	}
	rig.podDeleteErr = nil
	rig.views(strayViews(300))
	rig.poll()
	if n := rig.strayDeleted(); n != 0 {
		t.Fatalf("stray deleted %d times after a delete whose outcome is unknown, want none", n)
	}
	if c := rig.metaCondition(); c == nil || !strings.Contains(c.Message, "delete failed") || !strings.Contains(c.Message, "left for a person") || strings.Contains(c.Message, "already restarted once") {
		t.Errorf("condition %+v on the next poll, want the failed delete named and the server left for a person", c)
	}
}

// A delete answered Conflict (the UID precondition: the pod changed) or
// NotFound deleted nothing: no restart is reported, the record entry is taken
// back, and the next poll judges the server afresh.
func TestADeleteThatDeletedNothingIsNotARestart(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.podDeleteErr = apierrors.NewConflict(schema.GroupResource{Resource: "pods"}, repairStray, errors.New("uid precondition failed"))
	rig.twoPollsOutside()
	if ev := strings.Join(rig.events(), "\n"); strings.Contains(ev, a2aBusMetaRepairedReason) {
		t.Errorf("events %q report a restart, but the delete deleted nothing", ev)
	}
	if c := rig.metaCondition(); c == nil || strings.Contains(c.Message, "restarted it once at") || !strings.Contains(c.Message, "nothing was restarted") {
		t.Errorf("condition %+v, want it to say nothing was restarted", c)
	}
	if _, ok := rig.repairRecord()[repairStray]; ok {
		t.Errorf("repair record %+v kept for a delete that deleted nothing", rig.repairRecord())
	}
	rig.podDeleteErr = nil
	rig.views(strayViews(300))
	rig.poll()
	if n := rig.strayDeleted(); n != 1 {
		t.Fatalf("stray deleted %d times on the next poll, want once", n)
	}
}

// An error inside the repair (here the restart record's patch is refused)
// doesn't hide the report: the condition still names the server, and says
// the operator couldn't try a restart this poll.
func TestARepairErrorStillNamesTheServer(t *testing.T) {
	rig := newBusRepairRig(t)
	rig.patchFailOn = a2aBusMetaRepairAnnotation
	rig.twoPollsOutside()
	c := rig.metaCondition()
	if c == nil || c.Status != metav1.ConditionFalse || !strings.Contains(c.Message, repairStray) || !strings.Contains(c.Message, "couldn't try a restart") {
		t.Fatalf("condition %+v, want False naming the server and saying the restart couldn't be tried", c)
	}
	if n := rig.strayDeleted(); n != 0 {
		t.Errorf("stray deleted %d times though its record couldn't be written", n)
	}
}
