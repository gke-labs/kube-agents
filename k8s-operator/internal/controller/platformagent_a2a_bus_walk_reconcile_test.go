package controller

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

const (
	busWalkImage21017 = "nats:2.10.29-alpine@sha256:b83efabe3e7def1e0a4a31ec6e078999bb17c80363f881df35edc70fcb6bb927"
	busWalkImage21117 = "nats:2.11.17-alpine@sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00"
	busWalkImage21215 = "nats:2.12.15-alpine@sha256:b270f5e2428354c0335612694d7dd2fb588148e567a5757fdff325ef9c9332e6"
	// The pin before 2.14.11, which no hop lists.
	busWalkImage21410 = "nats:2.14.10-alpine@sha256:311da47e2f31c26e99c623cd78d486a1e8ab039c49b32652770bb91a4f70512e"
)

// walkRig drives guardA2ABusVersion over a busWalkRig, with the walk's clock.
type walkRig struct {
	*busWalkRig
	clock time.Time
	last  a2aBusGuard
	// confHash is the bus config hash the reconcile renders; it is applied
	// to the StatefulSet's pod template with the image.
	confHash string
}

func newWalkRig(t *testing.T, replicas int, running, liveImage string, rec string) *walkRig {
	t.Helper()
	t.Setenv(a2aNATSHopImagesEnvVar, "")
	t.Setenv(a2aNATSImageEnvVar, "")
	rig := &walkRig{busWalkRig: newBusWalkRig(t, replicas, running), clock: busStreamsTestNow}
	prev := a2aBusWalkNow
	a2aBusWalkNow = func() time.Time { return rig.clock }
	t.Cleanup(func() { a2aBusWalkNow = prev })
	rig.setLiveImage(liveImage)
	if rec != "" {
		agent := rig.agent()
		if agent.Annotations == nil {
			agent.Annotations = map[string]string{}
		}
		agent.Annotations[a2aBusVersionAnnotation] = rec
		if err := rig.cl.Update(context.Background(), agent); err != nil {
			t.Fatal(err)
		}
	}
	return rig
}

func (rig *walkRig) setLiveImage(image string) {
	rig.t.Helper()
	sts := rig.sts()
	sts.Spec.Template.Spec.Containers = []corev1.Container{{Name: a2aNATSServerContainer, Image: image}}
	if rig.confHash != "" {
		if sts.Spec.Template.Annotations == nil {
			sts.Spec.Template.Annotations = map[string]string{}
		}
		sts.Spec.Template.Annotations[a2aConfigHashAnnotation] = rig.confHash
	}
	if err := rig.cl.Update(context.Background(), sts); err != nil {
		rig.t.Fatal(err)
	}
}

// reconcile runs the guard once and, as the reconcile does, applies its
// image to the StatefulSet; it then moves the clock 15s.
func (rig *walkRig) reconcile() a2aBusGuard {
	rig.t.Helper()
	g, err := rig.poller.r.guardA2ABusVersion(context.Background(), rig.agent(), rig.confHash)
	if err != nil {
		rig.t.Fatal(err)
	}
	if g.image != "" {
		rig.setLiveImage(g.image)
	}
	rig.last = g
	rig.clock = rig.clock.Add(15 * time.Second)
	return g
}

// rolled makes every server report v, as a finished roll does.
func (rig *walkRig) rolled(v string) {
	for pod := range rig.version {
		rig.version[pod] = v
	}
}

func (rig *walkRig) record() string {
	rig.t.Helper()
	raw, ok := rig.agent().Annotations[a2aBusVersionAnnotation]
	if !ok {
		return ""
	}
	var rec a2aBusVersionRecord
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		return "unreadable"
	}
	return rec.Version.String()
}

func recJSON(v string) string { return `{"version":"` + v + `"}` }

func TestAFreshInstallRendersThePinWithNoWalk(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", "", "")
	if err := rig.cl.Delete(context.Background(), rig.sts()); err != nil {
		t.Fatal(err)
	}
	g, err := rig.poller.r.guardA2ABusVersion(context.Background(), rig.agent(), rig.confHash)
	if err != nil {
		t.Fatal(err)
	}
	if g.image != defaultA2ANATSImage || g.requeue != 0 || g.version.reason != a2aBusVersionReasonCurrent {
		t.Fatalf("guard = %+v, want the pin, no requeue, Current", g)
	}
}

func TestABusOn2_11StepsTo2_12AfterTheGateHoldsFourReads(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	for i := 1; i <= 3; i++ {
		g := rig.reconcile()
		if g.image != busWalkImage21117 || g.requeue != a2aBusWalkPoll || g.version.reason != a2aBusVersionReasonStepping {
			t.Fatalf("read %d: guard = %+v, want 2.11.17 kept, requeue %s, Stepping", i, g, a2aBusWalkPoll)
		}
	}
	g := rig.reconcile()
	if g.image != busWalkImage21215 || rig.record() != "2.12.15" {
		t.Fatalf("fourth read: image %s record %s, want 2.12.15 rendered and recorded", g.image, rig.record())
	}
	for _, want := range []string{"2.14.11", "2.12.15"} {
		if !strings.Contains(g.version.message, want) {
			t.Errorf("message lacks %q: %s", want, g.version.message)
		}
	}
}

func TestPassesCloserThanTheDwellIntervalDontCount(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	for i := 0; i < 6; i++ {
		g, err := rig.poller.r.guardA2ABusVersion(context.Background(), rig.agent(), rig.confHash)
		if err != nil {
			t.Fatal(err)
		}
		if g.image != busWalkImage21117 {
			t.Fatalf("read %d, all within one second: stepped to %s", i, g.image)
		}
		rig.clock = rig.clock.Add(time.Second)
	}
}

func TestAFailingReadResetsTheDwell(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	rig.reconcile()
	rig.reconcile()
	rig.version["test-agent-a2a-nats-1"] = "2.10.29"
	rig.reconcile()
	rig.version["test-agent-a2a-nats-1"] = "2.11.17"
	rig.reconcile()
	if g := rig.reconcile(); g.image != busWalkImage21117 {
		t.Fatalf("stepped after pass, pass, fail, pass, pass: %s", g.image)
	}
}

func TestTheLastHopRendersTheOperatorsOwnImage(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, recJSON("2.12.15"))
	var g a2aBusGuard
	for i := 0; i < 4; i++ {
		g = rig.reconcile()
	}
	if g.image != defaultA2ANATSImage || rig.record() != "2.14.11" {
		t.Fatalf("image %s record %s, want the pin and 2.14.11", g.image, rig.record())
	}
	rig.rolled("2.14.11")
	for i := 0; i < 4; i++ {
		g = rig.reconcile()
	}
	if g.image != defaultA2ANATSImage || g.requeue != 0 || g.version.reason != a2aBusVersionReasonCurrent {
		t.Fatalf("after the walk: guard = %+v, want the pin, no requeue, Current", g)
	}
}

// A bus on the pin before this one runs a version no hop lists. It keeps its
// image until the gate holds, then takes one step, to the operator's image.
func TestABusOnThePinBeforeStepsOnceToThePin(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.10", busWalkImage21410, recJSON("2.14.10"))
	for i := 1; i <= 3; i++ {
		g := rig.reconcile()
		if g.image != busWalkImage21410 || g.requeue != a2aBusWalkPoll || g.version.reason != a2aBusVersionReasonStepping {
			t.Fatalf("read %d: guard = %+v, want 2.14.10 kept, requeue %s, Stepping", i, g, a2aBusWalkPoll)
		}
	}
	g := rig.reconcile()
	if g.image != defaultA2ANATSImage || rig.record() != "2.14.11" {
		t.Fatalf("fourth read: image %s record %s, want the pin and 2.14.11", g.image, rig.record())
	}
	rig.rolled("2.14.11")
	for i := 0; i < 4; i++ {
		g = rig.reconcile()
	}
	if g.image != defaultA2ANATSImage || g.requeue != 0 || g.version.reason != a2aBusVersionReasonCurrent {
		t.Fatalf("after the step: guard = %+v, want the pin, no requeue, Current", g)
	}
}

func TestARecordlessBusOn2_10WalksFrom2_10(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", busWalkImage21017, "")
	g := rig.reconcile()
	if g.image != busWalkImage21017 || rig.record() != "2.10.29" {
		t.Fatalf("image %s record %s, want 2.10.29 kept and recorded", g.image, rig.record())
	}
	for i := 0; i < 3; i++ {
		g = rig.reconcile()
	}
	if g.image != busWalkImage21117 || rig.record() != "2.11.17" {
		t.Fatalf("image %s record %s, want the 2.11.17 hop", g.image, rig.record())
	}
}

func TestAHopThatNeverPassesIsReportedStuckAfter15Minutes(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	rig.views(metaViews("test-agent-a2a-nats-0"))
	g := rig.reconcile()
	if g.version.reason != a2aBusVersionReasonStepping {
		t.Fatalf("first read: %+v, want Stepping", g.version)
	}
	rig.clock = rig.clock.Add(15 * time.Minute)
	g = rig.reconcile()
	if g.image != busWalkImage21117 || g.version.reason != a2aBusVersionReasonHopStuck {
		t.Fatalf("after 15 minutes: guard = %+v, want 2.11.17 kept and HopStuck", g)
	}
	for _, want := range []string{"2.11.17", "test-agent-a2a-nats-2", "image", "quorum"} {
		if !strings.Contains(g.version.message, want) {
			t.Errorf("message lacks %q: %s", want, g.version.message)
		}
	}
	checkHopStuckFixUp(t, g.version.message)
}

// The HopStuck advice for a step image that won't pull: change the step's
// a2aBus.hopImages entry, at the same version, which the walk renders while
// no server has started the image the step renders; delete the stuck pod once
// the StatefulSet names it; and, where a server did start on the old image,
// the hand path. That isn't the pinned-image fix-up A2ABusImageHeld gives:
// no partition step, no image set back.
func checkHopStuckFixUp(t *testing.T, msg string) {
	t.Helper()
	for _, want := range []string{"a2aBus.hopImages", a2aNATSHopImagesEnvVar, "same version", "while no server has started the image the step renders", "Once the StatefulSet names it, delete the pod", "a partition above its ordinal", "by hand", "no partition step", a2aBusImageHeldConditionType} {
		if !strings.Contains(msg, want) {
			t.Errorf("message lacks %q: %s", want, msg)
		}
	}
	for _, bad := range []string{"rollingUpdate.partition", "set the partition", "set the StatefulSet's server image back", "repository is neither"} {
		if strings.Contains(msg, bad) {
			t.Errorf("message gives advice it shouldn't (%q): %s", bad, msg)
		}
	}
}

// What the HopStuck advice tells a person about a step image that won't pull
// is what a2aBusHopImage renders.
func TestAHopImageFixGoesThroughTheRepositoryRule(t *testing.T) {
	v, _ := parseA2ABusServerVersion("2.12.15")
	target := "mirror.example/x/nats:2.14.11-alpine"
	bad := "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine@sha256:" + strings.Repeat("a", 64)
	fixed := "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine@sha256:" + strings.Repeat("b", 64)
	other := "registry.example/y/nats:2.12.15-alpine"
	hopsWith := func(img string) []a2aBusHop { return []a2aBusHop{{Version: v, Image: img}} }
	// A corrected digest in the same repository, through the entry, isn't
	// rendered: the running image of that version from that repository is kept.
	if got := a2aBusHopImage(v, bad, target, hopsWith(fixed)); got != bad {
		t.Errorf("same-repository entry: renders %s, want the running %s kept", got, bad)
	}
	// An entry in another repository is rendered.
	if got := a2aBusHopImage(v, bad, target, hopsWith(other)); got != other {
		t.Errorf("another repository: renders %s, want %s", got, other)
	}
	// The same correction set on the StatefulSet by hand is kept.
	if got := a2aBusHopImage(v, fixed, target, hopsWith(bad)); got != fixed {
		t.Errorf("hand-set correction: renders %s, want %s kept", got, fixed)
	}
	// On a Docker Hub install the running hop and the bus image share a
	// repository, so an entry moved to a mirror isn't rendered either.
	hub := "nats:2.12.15-alpine@sha256:" + strings.Repeat("c", 64)
	if got := a2aBusHopImage(v, hub, defaultA2ANATSImage, hopsWith(other)); got != hub {
		t.Errorf("Docker Hub install, mirrored entry: renders %s, want the running %s kept", got, hub)
	}
}

func TestAMirroredHopIsRenderedAndNotRefused(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", "mirror.example/x/nats:2.11.17-alpine", recJSON("2.11.17"))
	t.Setenv(a2aNATSImageEnvVar, "mirror.example/x/nats:2.14.11-alpine")
	t.Setenv(a2aNATSHopImagesEnvVar, "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.12.15=mirror.example/x/nats-hop-2-12-15:2.12.15-alpine,2.14.11=mirror.example/x/nats-hop-2-14-11:2.14.11-alpine")
	var g a2aBusGuard
	for i := 0; i < 4; i++ {
		g = rig.reconcile()
	}
	if g.image != "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine" || g.message != "" {
		t.Fatalf("guard = %+v, want the mirrored 2.12.15 hop and no hold", g)
	}
}

func TestAnUnreadableRecordHoldsTheWalk(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, "{")
	g := rig.reconcile()
	if g.message == "" || !strings.Contains(g.message, a2aBusVersionAnnotation) {
		t.Fatalf("guard = %+v, want today's unreadable-record hold", g)
	}
	for i := 0; i < 4; i++ {
		if g = rig.reconcile(); g.image == busWalkImage21215 {
			t.Fatal("stepped on an unreadable record")
		}
	}
}

func TestAPinnedImageDoesNotWalk(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	t.Setenv(a2aNATSImageEnvVar, "nats:2.12.15-alpine")
	g := rig.reconcile()
	if g.image != "nats:2.12.15-alpine" || g.requeue != 0 || g.version.reason != a2aBusVersionReasonPinned {
		t.Fatalf("guard = %+v, want the pinned image, no walk, Pinned", g)
	}
}

func TestAPinBelowTheFloorIsLoud(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", busWalkImage21017, recJSON("2.10.29"))
	t.Setenv(a2aNATSImageEnvVar, "nats:2.10.29-alpine")
	g := rig.reconcile()
	if g.version.reason != a2aBusVersionReasonBelowFloor || !strings.Contains(g.version.message, "2.11.0") {
		t.Fatalf("version = %+v, want BelowSupportedFloor naming 2.11.0", g.version)
	}
	select {
	case e := <-rig.recorder.Events:
		if !strings.HasPrefix(e, corev1.EventTypeWarning) || !strings.Contains(e, "2.11.0") {
			t.Errorf("event %q, want a Warning naming 2.11.0", e)
		}
	default:
		t.Error("no event")
	}
}

func TestNoHopWhileABusMigrationHolds(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	agent := rig.agent()
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Leg: string(busMigrationGrow), RunID: "1-3", Phase: string(busMigrationSnapshot)}
	if err := rig.cl.Status().Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	var g a2aBusGuard
	for i := 0; i < 5; i++ {
		g = rig.reconcile()
	}
	if g.image != busWalkImage21117 || !strings.Contains(g.version.message, "migration") {
		t.Fatalf("guard = %+v, want 2.11.17 kept while the migration holds", g)
	}
}

func TestAnOperatorRestartMidHopResumesAtTheRecordedHop(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, recJSON("2.12.15"))
	rig.reconcile()
	rig.reconcile()
	// A new operator: no memory.
	rig.poller.r = &PlatformAgentReconciler{Client: rig.cl, APIReader: rig.cl, Scheme: rig.poller.r.Scheme, Recorder: rig.recorder,
		busVarz: rig.poller.r.busVarz, busServerViews: rig.poller.r.busServerViews, busServerStreams: rig.poller.r.busServerStreams}
	for i := 1; i <= 3; i++ {
		if g := rig.reconcile(); g.image != busWalkImage21215 {
			t.Fatalf("read %d after the restart: %s, want 2.12.15 kept", i, g.image)
		}
	}
	if g := rig.reconcile(); g.image != defaultA2ANATSImage {
		t.Fatalf("fourth read after the restart: %s, want the pin", g.image)
	}
}

// No bus migration starts while the walk is under way; it starts once the
// bus is on the operator's version.
func TestABusMigrationWaitsForTheWalk(t *testing.T) {
	t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
	t.Setenv(a2aNATSImageEnvVar, "")
	m := newMigrationRig(t, busMigrationShrink, busMigrationPinning, 3, time.Now().Add(time.Hour))
	setBusProvisionedCondition(m.agent, true, "provision-job", metav1.Now())
	recorder := record.NewFakeRecorder(16)
	m.r.Recorder = recorder
	m.agent.Status.BusMigration = nil
	m.agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.11.17")}
	if err := m.r.resolveA2ABusReplicas(context.Background(), m.agent); err != nil {
		t.Fatal(err)
	}
	if run := m.agent.Status.BusMigration; run != nil {
		t.Fatalf("a migration started during the version walk: %+v", run)
	}
	select {
	case e := <-recorder.Events:
		if !strings.Contains(e, "NATS server") || !strings.Contains(e, "2.14.11") {
			t.Errorf("event %q, want one naming the walk to 2.14.11", e)
		}
	default:
		t.Error("no Event for the waiting migration")
	}
	m.agent.Annotations[a2aBusVersionAnnotation] = recJSON("2.14.11")
	// On 2.14.11: its roll to it has finished, and a read found every server
	// on it (#8986).
	setBusRollout(t, m.cl, types.NamespacedName{Namespace: m.sts.Namespace, Name: m.sts.Name}, 3)
	m.r.busServersSettled.Store(m.agent.UID, true)
	if err := m.r.resolveA2ABusReplicas(context.Background(), m.agent); err != nil {
		t.Fatal(err)
	}
	if m.agent.Status.BusMigration == nil {
		t.Error("no migration started once the bus was on 2.14.11")
	}
}

// The last step is gated like the others: Current only once every server is
// current on the operator's version, and a migration waits until then.
func TestTheLastStepIsGatedBeforeCurrent(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, recJSON("2.12.15"))
	for i := 0; i < 4; i++ {
		rig.reconcile()
	}
	if rig.record() != "2.14.11" {
		t.Fatalf("record %s, want 2.14.11", rig.record())
	}
	// The roll to the pin hasn't finished: servers still report 2.12.15.
	g := rig.reconcile()
	if g.version.reason != a2aBusVersionReasonStepping || g.requeue != a2aBusWalkPoll || !rig.poller.r.a2aBusWalking(rig.agent()) {
		t.Fatalf("mid-roll to the pin: guard = %+v, walking %v; want Stepping, a requeue, still walking", g, rig.poller.r.a2aBusWalking(rig.agent()))
	}
	rig.rolled("2.14.11")
	for i := 0; i < 3; i++ {
		if g = rig.reconcile(); g.version.reason != a2aBusVersionReasonStepping {
			t.Fatalf("read %d on the pin: %+v, want Stepping until the dwell", i, g.version)
		}
	}
	g = rig.reconcile()
	if g.version.reason != a2aBusVersionReasonCurrent || g.requeue != 0 || rig.poller.r.a2aBusWalking(rig.agent()) {
		t.Fatalf("after the dwell on the pin: %+v, want Current, no requeue, not walking", g)
	}
}

func TestTheLastStepCanBeStuck(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, recJSON("2.12.15"))
	for i := 0; i < 4; i++ {
		rig.reconcile()
	}
	rig.rolled("2.14.11")
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.reconcile()
	rig.clock = rig.clock.Add(15 * time.Minute)
	if g := rig.reconcile(); g.version.reason != a2aBusVersionReasonHopStuck {
		t.Fatalf("a stuck last step: %+v, want HopStuck", g.version)
	}
}

// A hop list that leaves a version out, or whose image says another version,
// isn't used: the walk keeps the operator's own hops.
func TestAHopEnvThatSkipsOrMislabelsAHopIsNotUsed(t *testing.T) {
	for _, s := range []string{
		"2.14.11=nats:2.14.11-alpine",
		"2.12.15=nats:2.12.15-alpine,2.14.11=nats:2.14.11-alpine",
		"2.11.17=nats:2.11.17-alpine,2.12.15=nats:2.14.11-alpine,2.14.11=nats:2.14.11-alpine",
		"2.11.17=nats:latest,2.12.15=nats:2.12.15-alpine,2.14.11=nats:2.14.11-alpine",
	} {
		t.Setenv(a2aNATSHopImagesEnvVar, s)
		if got := a2aBusHops(); !reflect.DeepEqual(got, defaultA2ANATSHopImages) {
			t.Errorf("%q: hops = %+v, want the compiled defaults", s, got)
		}
	}
}

// An image edited into the StatefulSet at the hop's version, from another
// repository, isn't kept: the walk renders the hop's own image.
func TestAnEditedLiveImageIsNotKeptByTheWalk(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", "evil.example/nats:2.11.17-alpine", recJSON("2.11.17"))
	if g := rig.reconcile(); g.image != busWalkImage21117 {
		t.Fatalf("image %s, want the 2.11.17 hop's own image", g.image)
	}
}

// A record no hop or running image matches, over a bus running another
// version, holds the bus rather than step from the record.
func TestARecordTheBusDoesntRunHoldsTheBus(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", busWalkImage21017, recJSON("2.11.20"))
	g := rig.reconcile()
	if g.image != "" || !strings.Contains(g.message, "2.11.20") || !strings.Contains(g.message, "2.10.29") {
		t.Fatalf("guard = %+v, want the StatefulSet held, naming both versions", g)
	}
}

// A gate that passes and then fails again after 15 minutes on the hop isn't
// stuck at once: the clock runs from the last pass.
func TestAFlappingGateIsNotStuckRightAfterAPass(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.reconcile()
	rig.clock = rig.clock.Add(20 * time.Minute)
	rig.views(metaViews("test-agent-a2a-nats-0", "test-agent-a2a-nats-2"))
	rig.reconcile()
	rig.views(metaViews("test-agent-a2a-nats-0"))
	if g := rig.reconcile(); g.version.reason == a2aBusVersionReasonHopStuck {
		t.Fatalf("stuck one read after a pass: %+v", g.version)
	}
}

// A stuck hop warns once, however its failing signal's detail changes.
func TestAStuckHopWarnsOnce(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.reconcile()
	rig.clock = rig.clock.Add(15 * time.Minute)
	writeVersion := func() {
		agent := rig.agent()
		setA2ABusVersionCondition(agent, rig.last.version, metav1.Now())
		if err := rig.cl.Status().Update(context.Background(), agent); err != nil {
			t.Fatal(err)
		}
	}
	rig.reconcile()
	writeVersion()
	rig.version["test-agent-a2a-nats-1"] = "2.10.29"
	rig.reconcile()
	writeVersion()
	warnings := 0
	for len(rig.recorder.Events) > 0 {
		if e := <-rig.recorder.Events; strings.Contains(e, a2aBusVersionReasonHopStuck) {
			warnings++
		}
	}
	if warnings != 1 {
		t.Errorf("%d HopStuck warnings, want 1", warnings)
	}
}

// A stuck hop sets Degraded with the condition's message and keeps Ready, below
// a server outside the meta group and above the spec's resource refusals.
func TestAStuckHopSetsDegradedWhileKeepingReadyTrue(t *testing.T) {
	r, stored, state := settledA2AInstall(t)
	ctx := context.Background()
	markA2AWorkloadsReady(t, r, stored.Namespace)
	state.busVersion = a2aBusVersionState{status: metav1.ConditionFalse, reason: a2aBusVersionReasonHopStuck, message: "stuck on 2.12.15"}
	phase, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state)
	if err != nil {
		t.Fatal(err)
	}
	if phase != readyPhase {
		t.Fatalf("phase = %q, want %q", phase, readyPhase)
	}
	if d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType); d == nil || d.Reason != conditionReasonA2ABusVersionHopStuck || d.Message != "stuck on 2.12.15" {
		t.Fatalf("Degraded = %+v, want %s", d, conditionReasonA2ABusVersionHopStuck)
	}
	if c := meta.FindStatusCondition(stored.Status.Conditions, a2aBusServerVersionConditionType); c == nil || c.Reason != a2aBusVersionReasonHopStuck {
		t.Fatalf("%s = %+v, want HopStuck written", a2aBusServerVersionConditionType, c)
	}
	meta.SetStatusCondition(&stored.Status.Conditions, metav1.Condition{
		Type: busMetaCurrentConditionType, Status: metav1.ConditionFalse, Reason: busMetaReasonServerOutside, Message: "outside",
	})
	if _, _, err := r.updateStatusReady(ctx, stored, "", otlpSourceNone, r.resolveNetpolProfile(ctx, stored), state); err != nil {
		t.Fatal(err)
	}
	if d := meta.FindStatusCondition(stored.Status.Conditions, degradedConditionType); d == nil || d.Reason != conditionReasonA2ABusServerOutsideMetaGroup {
		t.Fatalf("Degraded with a server outside = %+v, want the meta group to outrank the walk", d)
	}
}

// A step whose roll never finishes (a pod that can't pull the step's image,
// the mirrored-install case) is reported stuck too: its clock runs from the
// step once the roll has had as long again to finish.
func TestAStepWhoseRollNeverFinishesIsReportedStuck(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	for i := 0; i < 4; i++ {
		rig.reconcile()
	}
	if rig.record() != "2.12.15" {
		t.Fatalf("record %s, want the 2.12.15 step taken", rig.record())
	}
	rig.setReady(2)
	rig.reconcile()
	rig.clock = rig.clock.Add(2 * a2aBusWalkStuckAfter)
	if g := rig.reconcile(); g.version.reason != a2aBusVersionReasonHopStuck || !strings.Contains(g.version.message, "rolling") {
		t.Fatalf("a roll stuck for %s: %+v, want HopStuck naming the roll", 2*a2aBusWalkStuckAfter, g.version)
	}
}

// A config change that would roll the bus (a hashed nats.conf change) rolls
// alone, at the version the bus runs: a reconcile that renders a new config
// hash doesn't take a step, even on the read that would have, and the dwell
// starts again after the config roll.
func TestAConfigChangeRollsAloneBeforeTheNextStep(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	rig.confHash = "config-1"
	rig.setLiveImage(busWalkImage21117)
	for i := 0; i < 3; i++ {
		rig.reconcile()
	}
	rig.confHash = "config-2"
	g := rig.reconcile()
	if g.image != busWalkImage21117 || rig.record() != "2.11.17" {
		t.Fatalf("a config change on the fourth read: image %s record %s, want 2.11.17 kept and recorded", g.image, rig.record())
	}
	if rig.sts().Spec.Template.Annotations[a2aConfigHashAnnotation] != "config-2" {
		t.Fatal("the config change wasn't applied at 2.11.17")
	}
	for i := 1; i <= 3; i++ {
		if g = rig.reconcile(); g.image != busWalkImage21117 {
			t.Fatalf("read %d after the config roll: %s, want 2.11.17 until the dwell holds again", i, g.image)
		}
	}
	if g = rig.reconcile(); g.image != busWalkImage21215 {
		t.Fatalf("fourth read after the config roll: %s, want the 2.12.15 step", g.image)
	}
}

// At the start of a walk, a config roll already in flight (an upgrade that
// changes nats.conf and the bus version together) finishes before the first
// step: the gate needs a settled bus.
func TestAConfigRollInFlightDelaysTheFirstStep(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	rig.setReady(2)
	for i := 0; i < 6; i++ {
		if g := rig.reconcile(); g.image != busWalkImage21117 {
			t.Fatalf("read %d with the config roll in flight: %s, want 2.11.17 kept", i, g.image)
		}
	}
	rig.setReady(3)
	var g a2aBusGuard
	for i := 0; i < 4; i++ {
		g = rig.reconcile()
	}
	if g.image != busWalkImage21215 {
		t.Fatalf("after the roll settled and four reads: %s, want the 2.12.15 step", g.image)
	}
}

// A record below the first hop over a bus running an image whose tag says no
// version holds the bus: the tag can't say what runs, so a step from the
// record could start an older server on its stores. The servers decide the
// record: they report 2.15.0, so that is recorded and advised, never the
// stale 2.10.29 below them (#8568 review).
func TestAnUnversionedLiveImageUnderAPreHopRecordHoldsTheBus(t *testing.T) {
	rig := newWalkRig(t, 3, "2.15.0", "nats:latest", recJSON("2.10.29"))
	g := rig.reconcile()
	if g.image != "" || rig.record() != "2.15.0" || strings.Contains(g.message, "2.10.29") || !strings.Contains(g.message, "2.15.0 or later") {
		t.Fatalf("guard = %+v, record %s; want the StatefulSet held, the record at 2.15.0 and nothing below it advised", g, rig.record())
	}
}

// A bus reshape asked for while the walk is under way is refused, as a
// busReplicas change waits: the two don't run together.
func TestABusReshapeIsRefusedDuringTheWalk(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, recJSON("2.12.15"))
	agent := rig.agent()
	setBusProvisionedCondition(agent, true, "provision-job", metav1.Now())
	refusal, _, answered := rig.poller.r.busReshapeRefusal(context.Background(), agent, "n1")
	if answered || !strings.Contains(refusal, "NATS server") {
		t.Fatalf("refusal %q answered %v, want a refusal naming the version walk", refusal, answered)
	}
}

// A pass that rechecks plugin status comes back in time for the walk's next
// gate read, not only within the plugin recheck's 30 seconds.
func TestAPluginRecheckPassKeepsTheWalksPace(t *testing.T) {
	if got := pluginRecheckRequeue(0, a2aBusWalkPoll); got != a2aBusWalkPoll {
		t.Errorf("requeue %s while walking, want %s", got, a2aBusWalkPoll)
	}
	if got := pluginRecheckRequeue(0, 0); got != 30*time.Second {
		t.Errorf("requeue %s with no walk, want 30s", got)
	}
	if got := pluginRecheckRequeue(5*time.Second, a2aBusWalkPoll); got != 5*time.Second {
		t.Errorf("requeue %s with the TASKS wait due in 5s, want 5s", got)
	}
}

// A record below the version the bus runs never makes the operator render an
// older server: the walk starts from what runs, which becomes the record, and
// an image from another repository at a newer version holds the bus.
func TestARecordBelowTheRunningVersionNeverRendersAnOlderImage(t *testing.T) {
	for _, c := range []struct {
		running, live, rec string
		wantImage          string // "" = held
		wantRecord         string
	}{
		{"2.14.11", defaultA2ANATSImage, "2.11.17", defaultA2ANATSImage, "2.14.11"},
		{"2.14.11", defaultA2ANATSImage, "2.12.15", defaultA2ANATSImage, "2.14.11"},
		{"2.12.15", busWalkImage21215, "2.11.17", busWalkImage21215, "2.12.15"},
		{"2.13.4", "nats:2.13.4-alpine", "2.11.17", "nats:2.13.4-alpine", "2.13.4"},
		{"2.14.11", "evil.example/nats:2.14.11-alpine", "2.11.17", defaultA2ANATSImage, "2.14.11"},
	} {
		t.Run(c.live+"/"+c.rec, func(t *testing.T) {
			rig := newWalkRig(t, 3, c.running, c.live, recJSON(c.rec))
			g := rig.reconcile()
			if g.image != c.wantImage || rig.record() != c.wantRecord {
				t.Fatalf("bus runs %s, record %s: rendered %q, record %s; want %q, %s", c.live, c.rec, g.image, rig.record(), c.wantImage, c.wantRecord)
			}
		})
	}
}

// With no record, a running image from a foreign repository isn't trusted to
// start a walk from: the bus is held, and the guard's message doesn't need a
// record to say so.
func TestARecordlessBusOnAForeignImageIsHeld(t *testing.T) {
	for _, live := range []string{"other.example/nats:2.10.29-alpine", "evil.example/nats:2.12.15-alpine"} {
		t.Run(live, func(t *testing.T) {
			rig := newWalkRig(t, 3, "2.10.29", live, "")
			g := rig.reconcile()
			if g.image != "" || g.message == "" || rig.record() != "" {
				t.Fatalf("guard = %+v, record %q; want the StatefulSet held, a message, no record written", g, rig.record())
			}
		})
	}
}

// A pin the guard refuses (older than the record) doesn't report Pinned: the
// bus keeps running the recorded server, and A2ABusImageHeld says so.
func TestARefusedPinIsNotReportedAsRunning(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", defaultA2ANATSImage, recJSON("2.14.11"))
	t.Setenv(a2aNATSImageEnvVar, "nats:2.10.29-alpine")
	g := rig.reconcile()
	if g.message == "" || g.version.reason != "" {
		t.Fatalf("guard = %+v; want A2ABusImageHeld and no A2ABusServerVersion", g)
	}
	for len(rig.recorder.Events) > 0 {
		if e := <-rig.recorder.Events; strings.Contains(e, a2aBusVersionReasonBelowFloor) {
			t.Errorf("a BelowSupportedFloor Warning for a pin the bus doesn't run: %s", e)
		}
	}
}

// Every return after the A2A reconcile keeps the walk's pace: a parked pass's
// 30-second requeue, or none at all, comes back by the walk's next gate read.
func TestEveryReturnKeepsTheWalksPace(t *testing.T) {
	for _, c := range []struct{ after, want time.Duration }{
		{30 * time.Second, a2aBusWalkPoll},
		{0, a2aBusWalkPoll},
		{5 * time.Second, 5 * time.Second},
	} {
		if got := requeueNoLaterThan(c.after, a2aBusWalkPoll); got != c.want {
			t.Errorf("requeue %s with the walk on: %s, want %s", c.after, got, c.want)
		}
	}
	if got := requeueNoLaterThan(30*time.Second, 0); got != 30*time.Second {
		t.Errorf("requeue with no walk: %s, want 30s", got)
	}
}

// A bus on another repository's image at the recorded version, below the
// first hop, takes the next step from there: the stores and the image agree,
// so the walk goes on to the operator's own hop image (#8526).
func TestAForeignImageAtTheRecordedVersionTakesTheNextStep(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", "mirror.example/x/nats:2.10.29-alpine", recJSON("2.10.29"))
	g := rig.reconcile()
	if g.image != "mirror.example/x/nats:2.10.29-alpine" || g.message != "" {
		t.Fatalf("first read: guard = %+v, want the running image kept and nothing held", g)
	}
	for i := 0; i < 3; i++ {
		g = rig.reconcile()
	}
	if g.image != busWalkImage21117 || rig.record() != "2.11.17" {
		t.Fatalf("after the dwell: image %s record %s, want the 2.11.17 hop", g.image, rig.record())
	}
}

// The operator's own image set by hand over a bus whose servers still run an
// older version isn't adopted as the record: the walk goes on from the record
// and renders its next step, so no roll jumps several versions (#8526).
func TestTheOperatorsImageSetByHandOverAnOlderBusIsNotAdopted(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", defaultA2ANATSImage, recJSON("2.10.29"))
	g := rig.reconcile()
	if rig.record() == "2.14.11" || g.version.reason == a2aBusVersionReasonCurrent {
		t.Fatalf("record %s, condition %+v; want no adoption of 2.14.11 and no Current while the servers run 2.10.29", rig.record(), g.version)
	}
	if g.image == defaultA2ANATSImage {
		t.Fatalf("rendered %s over servers on 2.10.29, want the walk's own step", g.image)
	}
}

// Once a newer server has started on the stores, the record follows it: the
// stores can't go back.
func TestTheRecordFollowsANewerServerThatHasStarted(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", defaultA2ANATSImage, recJSON("2.10.29"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.11"
	rig.reconcile()
	if rig.record() != "2.14.11" {
		t.Fatalf("record %s with a server already on 2.14.11, want 2.14.11", rig.record())
	}
}

// The recordless hold's advice releases it: recording the version the bus
// runs lets the walk step on from there, never straight to the operator's
// version (#8526).
func TestTheRecordlessHoldsAdviceReleasesIt(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", "mirror.example/x/nats:2.10.29-alpine", "")
	g := rig.reconcile()
	if g.image != "" || !strings.Contains(g.message, "Record the version the bus runs") || strings.Contains(g.message, "back to this operator's") {
		t.Fatalf("guard = %+v, want a hold whose advice is to record the version", g)
	}
	agent := rig.agent()
	agent.Annotations = map[string]string{a2aBusVersionAnnotation: recJSON("2.10.29")}
	if err := rig.cl.Update(context.Background(), agent); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 4; i++ {
		g = rig.reconcile()
	}
	if g.image != busWalkImage21117 {
		t.Fatalf("after recording 2.10.29: %s, want the 2.11.17 hop", g.image)
	}
}

// A server already running a newer version than the record, whatever image
// the StatefulSet names, means the stores have seen that version: the record
// follows the newest server, and nothing older is rendered over it (#8526).
func TestTheRecordFollowsTheNewestServerNotTheStatefulSetsImage(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.12.15"
	g := rig.reconcile()
	if rig.record() != "2.12.15" || g.image == busWalkImage21117 {
		t.Fatalf("record %s, rendered %s; want the record at 2.12.15 and nothing older rendered", rig.record(), g.image)
	}
}

// A server whose version can't be read, with the StatefulSet naming a newer
// image than the record, may have started that image on the stores: the bus
// is held rather than rendered older (#8526).
func TestAnUnreadableServerUnderANewerImageHoldsTheBus(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	// The unread server has started on the hand-set image, above the record.
	setBusServerPod(t, rig, "test-agent-a2a-nats-2", defaultA2ANATSImage, true)
	r := rig.poller.r
	inner := r.busVarz
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		if pod.Name == "test-agent-a2a-nats-2" {
			return a2aBusVarz{}, errors.New("connection refused")
		}
		return inner(ctx, a, pod)
	}
	g := rig.reconcile()
	if g.image != "" || rig.record() != "2.11.17" || g.message == "" {
		t.Fatalf("guard = %+v, record %s; want the bus held", g, rig.record())
	}
}

// Below the first step, the operator's own image set by hand over servers
// still on the recorded version takes the one step those servers can take,
// rather than holding with advice that leads to a jump (#8526).
func TestTheOperatorsImageSetByHandBelowTheFirstStepTakesOneStep(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", defaultA2ANATSImage, recJSON("2.10.29"))
	g := rig.reconcile()
	if g.image != busWalkImage21117 || rig.record() != "2.11.17" {
		t.Fatalf("guard = %+v, record %s; want the 2.11.17 step", g, rig.record())
	}
}

// A server on a version that is no step, newer than the record, under a
// foreign image newer still, has written the stores at that version: the
// hold records it, so it isn't forgotten if that server is put back (#8568).
func TestAHeldBusRecordsTheNewestServerItCantStepFrom(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", "mirror.example/x/nats:2.14.11-alpine", recJSON("2.10.29"))
	rig.version["test-agent-a2a-nats-2"] = "2.13.4"
	g := rig.reconcile()
	if g.image != "" || rig.record() != "2.13.4" {
		t.Fatalf("guard = %+v, record %s; want the bus held with the record at 2.13.4", g, rig.record())
	}
}

// That hold's advice doesn't name the StatefulSet's tag as the version to
// record: no server runs it, and recording it would let the operator's image
// roll over servers several versions behind. It names the newest version a
// server has run as the image to set (#8568).
func TestAHeldBusUnderAForeignNewerImageAdvisesTheNewestServersVersion(t *testing.T) {
	// 2.12 → 2.13 is within a released line, so an image at the newest
	// server is safe for every server and is advised.
	rig := newWalkRig(t, 3, "2.12.3", "mirror.example/x/nats:2.14.11-alpine", recJSON("2.12.3"))
	rig.version["test-agent-a2a-nats-2"] = "2.13.4"
	g := rig.reconcile()
	if strings.Contains(g.message, "Fix the annotation to the version the bus runs") || !strings.Contains(g.message, "set the bus StatefulSet's server container image to one that is NATS server 2.13.4") {
		t.Fatalf("message = %q; want advice to set the image to 2.13.4, not to record the StatefulSet's tag", g.message)
	}
}

// The newest server can be above the StatefulSet's tag too (a newer image
// partly rolled, then a lower foreign one set). With servers more than a
// released line apart (2.11 and 2.13) no image is safe for every server: the
// hold says so and names the ways out, never an edit to the record (#8568).
func TestAHeldBusWithServersTwoLinesApartSaysNoImageIsSafe(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.5", "mirror.example/x/nats:2.11.5-alpine", recJSON("2.10.29"))
	rig.version["test-agent-a2a-nats-2"] = "2.13.4"
	g := rig.reconcile()
	if g.image != "" || rig.record() != "2.13.4" {
		t.Fatalf("guard = %+v, record %s; want the bus held with the record at 2.13.4", g, rig.record())
	}
	if strings.Contains(g.message, "Fix the annotation") || !strings.Contains(g.message, "no image is safe for every server") || !strings.Contains(g.message, "loses the bus's data") {
		t.Fatalf("message = %q; want no image safe, the ways out, and no edit to the record", g.message)
	}
}

// The record hold's message doesn't call the StatefulSet's image foreign:
// the operator's own image set by hand over mixed servers reaches it too
// (#8568).
func TestTheRecordHoldDoesntCallTheOperatorsOwnImageForeign(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.3", defaultA2ANATSImage, recJSON("2.12.3"))
	rig.version["test-agent-a2a-nats-2"] = "2.13.4"
	g := rig.reconcile()
	if g.image != "" || strings.Contains(g.message, "isn't this operator's image") || !strings.Contains(g.message, "set the bus StatefulSet's server container image to one that is NATS server 2.13.4") {
		t.Fatalf("guard = %+v; want the bus held, advice to set 2.13.4, and no claim that the operator's image is foreign", g)
	}
}

// A record below a running server, under a tag that says no version, must
// never be held with advice to set an image below that server (#8568 review).
func TestAStaleRecordUnderAnUnversionedTagNeverAdvisesAnImageBelowARunningServer(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", "nats:alpine", recJSON("2.10.29"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.11"
	g := rig.reconcile()
	if strings.Contains(g.message, "set the bus StatefulSet's server container image to one that is NATS server 2.10.29") {
		t.Fatalf("record %s, message = %q; advises an image below a server on 2.14.11", rig.record(), g.message)
	}
}

// That hold records the newest server. Servers on 2.10 and 2.14 are more
// than a released line apart, so no image is safe: the hold names the ways
// out, the annotation among them.
func TestAStaleRecordUnderAnUnversionedTagRecordsTheNewestServer(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", "nats:alpine", recJSON("2.10.29"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.11"
	g := rig.reconcile()
	if g.image != "" || rig.record() != "2.14.11" {
		t.Fatalf("guard = %+v, record %s; want the bus held with the record at 2.14.11", g, rig.record())
	}
	if !strings.Contains(g.message, "no image is safe for every server") || !strings.Contains(g.message, a2aBusVersionAnnotation) || !strings.Contains(g.message, "loses the bus's data") {
		t.Fatalf("message = %q; want no image safe, and the annotation named with its data loss", g.message)
	}
}

// With a server unreadable, the newest version can't be known: the bus is
// held without advising any image.
func TestAStaleRecordUnderAnUnversionedTagWithAnUnreadableServerAdvisesNoImage(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", "nats:alpine", recJSON("2.10.29"))
	r := rig.poller.r
	inner := r.busVarz
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		if pod.Name == "test-agent-a2a-nats-2" {
			return a2aBusVarz{}, errors.New("connection refused")
		}
		return inner(ctx, a, pod)
	}
	g := rig.reconcile()
	if g.image != "" || g.message == "" || strings.Contains(g.message, "set the bus") || strings.Contains(g.message, "newer than NATS server") || !strings.Contains(g.message, "spec.updateStrategy.rollingUpdate.partition") || !strings.Contains(g.message, "never started") {
		t.Fatalf("guard = %+v; want the bus held, no image advised, and no claim the tag is newer", g)
	}
}

// Servers newer than the operator's own version, under a hand-set image, are
// recorded before the guard reads the record, so the operator's older image
// is refused rather than rolled over them (#8568 review).
func TestServersNewerThanTheOperatorsVersionRefuseItsOlderImage(t *testing.T) {
	rig := newWalkRig(t, 3, "2.15.0", "mirror.example/x/nats:2.15.0-alpine", recJSON("2.12.15"))
	g := rig.reconcile()
	if g.image == defaultA2ANATSImage || rig.record() != "2.15.0" {
		t.Fatalf("guard = %+v, record %s; want the record at 2.15.0 and the operator's 2.14.11 image not rendered", g, rig.record())
	}
}

// The newest server is read on every record path, not only under a newer
// tag: a server above the record under the recorded step's own image raises
// the record, so that step's older image isn't rendered over it. The other
// servers are one released line behind, so the walk renders 2.12.15 for
// them, on every pass (#8568 review).
func TestAServerAboveTheRecordUnderTheRecordedStepsImageRaisesTheRecord(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.12.15"
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); rig.record() != "2.12.15" || g.image != busWalkImage21215 || g.message != "" {
			t.Fatalf("pass %d = %+v, record %s; want the record at 2.12.15 and its step rendered, no hold", pass, g, rig.record())
		}
	}
}

// A pin is judged against the newest server too: a pinned image above a
// stale record but below a running server is refused, not rendered over it
// (#8568 review).
func TestAPinBelowARunningServerIsRefusedThoughAboveTheRecord(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.11"
	t.Setenv(a2aNATSImageEnvVar, "mirror.example/x/nats:2.12.16-alpine")
	g := rig.reconcile()
	if g.image == "mirror.example/x/nats:2.12.16-alpine" || rig.record() != "2.14.11" || !strings.Contains(g.message, "2.14.11") {
		t.Fatalf("guard = %+v, record %s; want the 2.12.16 pin refused and the record at 2.14.11", g, rig.record())
	}
}

// The mixed-servers hold is decided from one read of each server, not two
// that a pod restarting between them could split (#8568 review).
func TestTheMixedHoldReadsEachServerOnce(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.11"
	r := rig.poller.r
	inner := r.busVarz
	reads := map[string]int{}
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		reads[pod.Name]++
		return inner(ctx, a, pod)
	}
	g := rig.reconcile()
	if g.image != "" || rig.record() != "2.14.11" {
		t.Fatalf("guard = %+v, record %s; want the mixed hold", g, rig.record())
	}
	for pod, n := range reads {
		if n != 1 {
			t.Errorf("%s read %d times, want once", pod, n)
		}
	}
}

// The mixed-servers hold lasts past one reconcile: once the newest server is
// the record, a second pass must not render it over servers several versions
// behind (#8568 second human review).
func TestTheMixedHoldLastsPastTheFirstReconcile(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.11"
	if g := rig.reconcile(); g.image != "" {
		t.Fatalf("first pass = %+v, want the hold", g)
	}
	if g := rig.reconcile(); g.image != "" {
		t.Fatalf("second pass = %+v, record %s; want the hold to last while servers lag several versions", g, rig.record())
	}
}

// The mixed hold lasts past one reconcile when the StatefulSet already names
// the operator's image: once the record is raised to it, the second pass
// must not count the bus as steady, skip the read and report Current while
// servers lag more than a released line behind (#8951).
func TestTheMixedHoldUnderTheOperatorsImageIsNotReportedCurrentOnItsSecondPass(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", defaultA2ANATSImage, recJSON("2.11.17"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.11"
	for pass := 1; pass <= 2; pass++ {
		g := rig.reconcile()
		if g.image != "" || g.message == "" || g.version.reason == a2aBusVersionReasonCurrent {
			t.Fatalf("pass %d = %+v, record %s; want the hold, not Current", pass, g, rig.record())
		}
	}
	// Once every server runs the record, the bus is steady again.
	rig.rolled("2.14.11")
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-0"}, pod); err != nil {
		t.Fatal(err)
	}
	now := metav1.Now()
	pod.Status.StartTime = &now
	if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	if g := rig.reconcile(); g.message != "" || g.version.reason != a2aBusVersionReasonCurrent {
		t.Fatalf("after the roll = %+v; want Current", g)
	}
	if g := rig.reconcile(); g.message != "" || g.version.reason != a2aBusVersionReasonCurrent {
		t.Fatalf("steady after the roll = %+v; want Current", g)
	}
}

// A steady bus with a running server whose /varz never answers still
// settles: a hold needs a server that answered behind the record, so an
// unanswering one alone doesn't keep every reconcile reading (#8951).
func TestASteadyBusWithAServerThatNeverAnswersStillSettles(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", defaultA2ANATSImage, recJSON("2.14.11"))
	unreadBusServers(rig, "test-agent-a2a-nats-1")
	r := rig.poller.r
	inner := r.busVarz
	reads := 0
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		reads++
		return inner(ctx, a, pod)
	}
	rig.reconcile()
	for pass := 2; pass <= 4; pass++ {
		reads = 0
		if g := rig.reconcile(); g.message != "" || reads != 0 {
			t.Fatalf("pass %d = %+v, %d /varz reads; want a settled bus read only when a pod changes", pass, g, reads)
		}
	}
}

// Hold rule: a normal step mid-roll (servers on the previous step, the
// record already the new one) never holds.
func TestTheHoldRuleLetsANormalStepRoll(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, recJSON("2.12.15"))
	rig.version["test-agent-a2a-nats-0"] = "2.11.17"
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.message != "" || g.image != busWalkImage21215 {
			t.Fatalf("pass %d = %+v; want the 2.12.15 step kept, no hold", pass, g)
		}
	}
}

// Hold rule: a server's first read failing and its second succeeding never
// leaves advice below the newest server, on either pass.
func TestTheHoldRuleNeverAdvisesBelowAServerReadLate(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", "nats:alpine", recJSON("2.10.29"))
	rig.version["test-agent-a2a-nats-2"] = "2.14.11"
	r := rig.poller.r
	inner := r.busVarz
	failed := false
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		if pod.Name == "test-agent-a2a-nats-2" && !failed {
			failed = true
			return a2aBusVarz{}, errors.New("connection refused")
		}
		return inner(ctx, a, pod)
	}
	for pass := 1; pass <= 2; pass++ {
		g := rig.reconcile()
		if g.image != "" || strings.Contains(g.message, "NATS server 2.10.29;") || strings.Contains(g.message, "one that is NATS server 2.10.29") {
			t.Fatalf("pass %d = %+v; want the bus held and nothing below 2.14.11 advised", pass, g)
		}
	}
	if rig.record() != "2.14.11" {
		t.Fatalf("record %s, want 2.14.11 once the server answered", rig.record())
	}
}

// Hold rule: a pin is judged by the released-line test, so 2.12 → 2.15
// (two released lines) is refused, on both passes.
func TestTheHoldRuleRefusesAPinTwoReleasedLinesUp(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, recJSON("2.12.15"))
	t.Setenv(a2aNATSImageEnvVar, "mirror.example/x/nats:2.15.0-alpine")
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.image == "mirror.example/x/nats:2.15.0-alpine" || g.message == "" {
			t.Fatalf("pass %d = %+v; want the 2.15.0 pin refused over servers on 2.12.15", pass, g)
		}
	}
}

// Hold rule: a missing pod counts as unread, so no roll happens while it is
// gone, on both passes.
func TestTheHoldRuleRollsNothingWithAPodMissing(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", "mirror.example/x/nats:2.12.15-alpine", recJSON("2.11.17"))
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-2"}, pod); err != nil {
		t.Fatal(err)
	}
	if err := rig.cl.Delete(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.image != "" || g.message == "" {
			t.Fatalf("pass %d = %+v; want no roll while a pod is missing", pass, g)
		}
	}
}

// Hold rule: a pre-release tag says no version, so its 2.15.0 is never taken
// for one; the operator's image replaces it over servers on 2.14.11.
func TestTheHoldRuleTreatsAPreReleaseTagAsUnversioned(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", "mirror.example/x/nats:2.15.0-rc.1-alpine", recJSON("2.14.11"))
	if v, ok := a2aBusImageVersion("mirror.example/x/nats:2.15.0-rc.1-alpine"); ok {
		t.Fatalf("a pre-release tag parsed as %s", v)
	}
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.image != defaultA2ANATSImage || g.message != "" {
			t.Fatalf("pass %d = %+v; want the operator's 2.14.11 image, no hold", pass, g)
		}
	}
}

// Hold rule: a steady bus is not read on every reconcile; a restarted pod
// triggers a read.
func TestTheHoldRuleReadsASteadyBusOnlyWhenAPodChanges(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", defaultA2ANATSImage, recJSON("2.14.11"))
	r := rig.poller.r
	inner := r.busVarz
	reads := 0
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		reads++
		return inner(ctx, a, pod)
	}
	rig.reconcile()
	reads = 0
	if g := rig.reconcile(); g.message != "" || reads != 0 {
		t.Fatalf("steady pass = %+v, %d /varz reads; want none", g, reads)
	}
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-1"}, pod); err != nil {
		t.Fatal(err)
	}
	now := metav1.Now()
	pod.Status.StartTime = &now
	if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	if rig.reconcile(); reads == 0 {
		t.Fatal("a restarted pod triggered no /varz read")
	}
	// A container restarted in place (same pod, same start time) too.
	reads = 0
	rig.reconcile()
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-0"}, pod); err != nil {
		t.Fatal(err)
	}
	pod.Status.ContainerStatuses = []corev1.ContainerStatus{{Name: a2aNATSServerContainer, RestartCount: 1}}
	if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	reads = 0
	if rig.reconcile(); reads == 0 {
		t.Fatal("a container restarted in place triggered no /varz read")
	}
}

// Hold rule: a walking reconcile reads each server once; the gate decides
// the step on the same read the final gate checks (#8568).
func TestTheHoldRuleReadsEachServerOnceWhileWalking(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	r := rig.poller.r
	inner := r.busVarz
	reads := map[string]int{}
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		reads[pod.Name]++
		return inner(ctx, a, pod)
	}
	rig.reconcile()
	if len(reads) != 3 {
		t.Fatalf("read %d servers, want all 3", len(reads))
	}
	for pod, n := range reads {
		if n != 1 {
			t.Errorf("%s read %d times in one walking reconcile, want once", pod, n)
		}
	}
}

// Hold rule: a pin on a bus with no record is judged against the newest
// server, which is recorded, and its message says the pin is older, without
// calling servers on the pin's own line lagging.
func TestTheHoldRuleJudgesARecordlessPinAgainstTheNewestServer(t *testing.T) {
	rig := newWalkRig(t, 3, "2.12.15", busWalkImage21215, "")
	rig.version["test-agent-a2a-nats-2"] = "2.14.11"
	t.Setenv(a2aNATSImageEnvVar, busWalkImage21215)
	for pass := 1; pass <= 2; pass++ {
		g := rig.reconcile()
		if g.image == busWalkImage21215 && g.message == "" {
			t.Fatalf("pass %d = %+v; want the 2.12.15 pin refused under a server on 2.14.11", pass, g)
		}
		if strings.Contains(g.message, "no image is safe") || strings.Contains(g.message, "test-agent-a2a-nats-0 runs") {
			t.Fatalf("pass %d message = %q; want the pin called older, no servers called lagging", pass, g.message)
		}
	}
	if rig.record() != "2.14.11" {
		t.Fatalf("record %s, want 2.14.11", rig.record())
	}
}

// setBusServerPod gives a rig pod a server container on image, which has run
// (started) or is still waiting on its image.
func setBusServerPod(t *testing.T, rig *walkRig, name, image string, started bool) {
	t.Helper()
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: name}, pod); err != nil {
		t.Fatal(err)
	}
	pod.Spec.Containers = append(pod.Spec.Containers, corev1.Container{Name: a2aNATSServerContainer, Image: image})
	if err := rig.cl.Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	cs := corev1.ContainerStatus{Name: a2aNATSServerContainer, Image: image}
	if started {
		cs.RestartCount = 3
		cs.State.Waiting = &corev1.ContainerStateWaiting{Reason: "CrashLoopBackOff"}
	} else {
		cs.State.Waiting = &corev1.ContainerStateWaiting{Reason: "ImagePullBackOff"}
	}
	pod.Status.ContainerStatuses = append(pod.Status.ContainerStatuses, cs)
	if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
}

// unreadBusServers makes the named servers' /varz fail.
func unreadBusServers(rig *walkRig, names ...string) {
	r := rig.poller.r
	inner := r.busVarz
	down := map[string]bool{}
	for _, n := range names {
		down[n] = true
	}
	r.busVarz = func(ctx context.Context, a *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		if down[pod.Name] {
			return a2aBusVarz{}, errors.New("connection refused")
		}
		return inner(ctx, a, pod)
	}
}

// Hold rule amendment: a hand downgrade below the record is repaired by a
// roll back to the record even with a server unread, when that server
// started on the downgraded image (below the record), on both passes.
func TestTheHoldRuleRepairsAHandDowngradeWithAServerUnread(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", busWalkImage21215, recJSON("2.14.11"))
	setBusServerPod(t, rig, "test-agent-a2a-nats-2", busWalkImage21215, true)
	unreadBusServers(rig, "test-agent-a2a-nats-2")
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.image != defaultA2ANATSImage {
			t.Fatalf("pass %d = %+v; want the roll back to the recorded 2.14.11", pass, g)
		}
	}
}

// Hold rule amendment: a bus whose servers never started (a broken image
// that never pulled) is rolled back to the record, on both passes.
func TestTheHoldRuleRepairsABusWhoseServersNeverStarted(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", "nats:2.14.11-alpin", recJSON("2.14.11"))
	names := []string{"test-agent-a2a-nats-0", "test-agent-a2a-nats-1", "test-agent-a2a-nats-2"}
	for _, n := range names {
		setBusServerPod(t, rig, n, "nats:2.14.11-alpin", false)
	}
	unreadBusServers(rig, names...)
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.image != defaultA2ANATSImage {
			t.Fatalf("pass %d = %+v; want the roll back to the operator's 2.14.11", pass, g)
		}
	}
}

// Hold rule amendment's guard: an unread server that started on an image
// above the record blocks the roll to the record, naming it, on both passes.
func TestTheHoldRuleHoldsARepairWhenAnUnreadServerStartedAboveTheRecord(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", "mirror.example/x/nats:2.15.0-alpine", recJSON("2.14.11"))
	setBusServerPod(t, rig, "test-agent-a2a-nats-2", "mirror.example/x/nats:2.15.0-alpine", true)
	unreadBusServers(rig, "test-agent-a2a-nats-2")
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.image != "" || !strings.Contains(g.message, "test-agent-a2a-nats-2 (mirror.example/x/nats:2.15.0-alpine)") {
			t.Fatalf("pass %d = %+v; want the roll held, naming the server that started on 2.15.0", pass, g)
		}
	}
}

// Hold rule: with no server listed (the pod list failed, or found none),
// nothing is known about what ran, so even a roll back to the record is
// blocked (#8568 review).
func TestTheHoldRuleBlocksARepairWhenNoServerIsListed(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", defaultA2ANATSImage, recJSON("2.14.11"))
	blockers := rig.poller.r.a2aBusUnreadBlockers(context.Background(), rig.agent(), a2aBusServers{read: true}, mustBusVersion(t, "2.14.11"))
	if len(blockers) == 0 {
		t.Fatal("no blocker with no server listed; want the repair blocked")
	}
}

// Hold rule: an unread server that started on an image whose tag says no
// version blocks the repair.
func TestTheHoldRuleHoldsARepairOverAnUnversionedStartedServer(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", "nats:latest", recJSON("2.14.11"))
	setBusServerPod(t, rig, "test-agent-a2a-nats-2", "nats:latest", true)
	unreadBusServers(rig, "test-agent-a2a-nats-2")
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.image != "" || !strings.Contains(g.message, "test-agent-a2a-nats-2 (nats:latest)") {
			t.Fatalf("pass %d = %+v; want the repair held, naming the unversioned server", pass, g)
		}
	}
}

// Hold rule: an image below N over servers more than a line apart says no
// image is safe, not "set an image at N or later".
func TestTheHoldRuleSaysNoImageIsSafeForAnOldImageOverServersApart(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", busWalkImage21117, recJSON("2.14.11"))
	rig.version["test-agent-a2a-nats-1"] = "2.11.17"
	t.Setenv(a2aNATSImageEnvVar, busWalkImage21117)
	g := rig.reconcile()
	if !strings.Contains(g.message, "no image is safe for every server") || strings.Contains(g.message, "or later") {
		t.Fatalf("message = %q; want no image safe, not advice to set one", g.message)
	}
}

// Hold rule: an unversioned pin on a bus with no record is rendered as
// before; it can't be judged by version, and the rule doesn't change it.
func TestTheHoldRuleLeavesAnUnversionedPinWithNoRecord(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", "example.com/nats:pinned", "")
	t.Setenv(a2aNATSImageEnvVar, "example.com/nats:pinned")
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.image != "example.com/nats:pinned" || g.message != "" {
			t.Fatalf("pass %d = %+v; want the unversioned pin rendered, no hold", pass, g)
		}
	}
}

// Hold rule: a pin more than a released line above a uniform bus gets the
// line-jump message, not "no image is safe": one a line up would be.
func TestTheHoldRuleGivesTheLineJumpMessageForAPinTooFarAbove(t *testing.T) {
	rig := newWalkRig(t, 3, "2.10.29", busWalkImage21017, recJSON("2.10.29"))
	t.Setenv(a2aNATSImageEnvVar, "mirror.example/x/nats:2.12.0-alpine")
	g := rig.reconcile()
	if g.image == "mirror.example/x/nats:2.12.0-alpine" || !strings.Contains(g.message, "more than one released minor line above a server") || strings.Contains(g.message, "no image is safe") {
		t.Fatalf("guard = %+v; want the 2.12 pin held with the line-jump message", g)
	}
}

// Hold rule: a status image reported as a bare digest or another tag doesn't
// block a repair over a server that started at the record.
func TestTheHoldRuleIgnoresAStatusImageWithNoVersion(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", busWalkImage21215, recJSON("2.14.11"))
	setBusServerPod(t, rig, "test-agent-a2a-nats-2", busWalkImage21215, true)
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-2"}, pod); err != nil {
		t.Fatal(err)
	}
	for i := range pod.Status.ContainerStatuses {
		if pod.Status.ContainerStatuses[i].Name == a2aNATSServerContainer {
			pod.Status.ContainerStatuses[i].Image = "sha256:b270f5e2428354c0335612694d7dd2fb588148e567a5757fdff325ef9c9332e6"
		}
	}
	if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	unreadBusServers(rig, "test-agent-a2a-nats-2")
	if g := rig.reconcile(); g.image != defaultA2ANATSImage {
		t.Fatalf("guard = %+v; want the repair to 2.14.11, a digest-only status image not blocking it", g)
	}
}

// #8687: with one server unread, the record is still raised to the newest
// server that answered, on the first pass.
func TestTheRecordIsRaisedFromReadableServersWithOneUnread(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", "nats:alpine", recJSON("2.10.29"))
	unreadBusServers(rig, "test-agent-a2a-nats-2")
	rig.reconcile()
	if rig.record() != "2.14.11" {
		t.Fatalf("record %s, want 2.14.11 from the two servers that answered", rig.record())
	}
}

// A versioned pin on a bus with no record, where no server answers: the
// unread hold has no recorded version to name and mustn't panic (#8568).
func TestTheUnreadHoldWithNoRecordDoesntPanic(t *testing.T) {
	rig := newWalkRig(t, 3, "2.14.11", busWalkImage21215, "")
	t.Setenv(a2aNATSImageEnvVar, "mirror.example/x/nats:2.15.0-alpine")
	unreadBusServers(rig, "test-agent-a2a-nats-0", "test-agent-a2a-nats-1", "test-agent-a2a-nats-2")
	for pass := 1; pass <= 2; pass++ {
		if g := rig.reconcile(); g.image != "" || g.message == "" {
			t.Fatalf("pass %d = %+v; want the change held with a message", pass, g)
		}
	}
}
