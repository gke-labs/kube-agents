package controller

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"
)

const (
	hopRenderMirrorPin = "mirror.example/x/nats:2.14.10-alpine"
	hopRenderBad21215  = "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	hopRenderFix21215  = "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
)

func hopRenderList(img21215 string) string {
	return "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.12.15=" + img21215 + ",2.14.10=mirror.example/x/nats-hop-2-14-10:2.14.10-alpine"
}

// hopRenderStuckRig is a three-server bus walking to 2.12.15, whose step
// image reached pod-2 and never pulled there; pods 0 and 1 still run 2.11.17.
func hopRenderStuckRig(t *testing.T, live, pin, hops string) *walkRig {
	t.Helper()
	rig := newWalkRig(t, 3, "2.11.17", live, recJSON("2.12.15"))
	t.Setenv(a2aNATSImageEnvVar, pin)
	t.Setenv(a2aNATSHopImagesEnvVar, hops)
	prev := strings.Replace(live, "2.12.15", "2.11.17", 1)
	setBusServerPod(t, rig, "test-agent-a2a-nats-0", prev, true)
	setBusServerPod(t, rig, "test-agent-a2a-nats-1", prev, true)
	setBusServerPod(t, rig, "test-agent-a2a-nats-2", live, false)
	unreadBusServers(rig, "test-agent-a2a-nats-2")
	return rig
}

// A tag or digest corrected in the step's entry, in the same repository,
// reaches a step whose image no pod has started: nothing runs it, so the
// no-respelling rule has nothing to protect.
func TestACorrectedHopEntryReachesAStepThatNeverPulled(t *testing.T) {
	rig := hopRenderStuckRig(t, hopRenderBad21215, hopRenderMirrorPin, hopRenderList(hopRenderFix21215))
	if g := rig.reconcile(); g.image != hopRenderFix21215 {
		t.Fatalf("guard = %+v, want the corrected entry %s rendered", g, hopRenderFix21215)
	}
}

// On a Docker Hub install the running hop shares the operator image's
// repository; an entry moved to a mirror still reaches a step that never
// pulled.
func TestAMirroredHopEntryReachesAStepThatNeverPulledOnADockerHubInstall(t *testing.T) {
	bad := "nats:2.12.15-alpine@sha256:" + strings.Repeat("c", 64)
	rig := hopRenderStuckRig(t, bad, "", hopRenderList(hopRenderFix21215))
	if g := rig.reconcile(); g.image != hopRenderFix21215 {
		t.Fatalf("guard = %+v, want the mirrored entry %s rendered", g, hopRenderFix21215)
	}
}

// A server that started on the step's image keeps it: the walk never
// respells an image a server has run.
func TestAHopImageAServerStartedOnIsKept(t *testing.T) {
	rig := hopRenderStuckRig(t, hopRenderBad21215, hopRenderMirrorPin, hopRenderList(hopRenderFix21215))
	setBusServerPodStatus(t, rig, "test-agent-a2a-nats-1", hopRenderBad21215, true)
	if g := rig.reconcile(); g.image != hopRenderBad21215 {
		t.Fatalf("guard = %+v, want the running %s kept", g, hopRenderBad21215)
	}
}

// A pod on the step's image whose server container has no status past
// Pending counts as started, so the image is kept.
func TestAHopImageWithAnUnknownServerIsKept(t *testing.T) {
	rig := hopRenderStuckRig(t, hopRenderBad21215, hopRenderMirrorPin, hopRenderList(hopRenderFix21215))
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-2"}, pod); err != nil {
		t.Fatal(err)
	}
	pod.Status.ContainerStatuses = nil
	if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	if g := rig.reconcile(); g.image != hopRenderBad21215 {
		t.Fatalf("guard = %+v, want the running %s kept", g, hopRenderBad21215)
	}
}

// A hop list that names other versions is ignored:
// a Warning says so once, and a stuck step's message names it and why.
func TestARejectedHopListIsReportedOnceAndNamedWhenStuck(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	t.Setenv(a2aNATSHopImagesEnvVar, "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.14.10=mirror.example/x/nats-hop-2-14-10:2.14.10-alpine")
	rig.views(metaViews("test-agent-a2a-nats-0"))
	rig.reconcile()
	rig.clock = rig.clock.Add(15 * time.Minute)
	g := rig.reconcile()
	if g.version.reason != a2aBusVersionReasonHopStuck {
		t.Fatalf("guard = %+v, want HopStuck", g)
	}
	for _, want := range []string{a2aNATSHopImagesEnvVar, "was ignored", "lists 2 versions", "the image the StatefulSet names for a step is kept"} {
		if !strings.Contains(g.version.message, want) {
			t.Errorf("HopStuck message lacks %q: %s", want, g.version.message)
		}
	}
	if n := countBusEvents(rig, a2aBusHopImagesIgnoredReason); n != 1 {
		t.Errorf("%d %s events over two reconciles, want 1", n, a2aBusHopImagesIgnoredReason)
	}
}

// A hop list that reads sends no Warning and adds nothing to the message.
func TestAValidHopListIsNotReported(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", "mirror.example/x/nats-hop-2-11-17:2.11.17-alpine", recJSON("2.11.17"))
	t.Setenv(a2aNATSImageEnvVar, hopRenderMirrorPin)
	t.Setenv(a2aNATSHopImagesEnvVar, hopRenderList("mirror.example/x/nats-hop-2-12-15:2.12.15-alpine"))
	g := rig.reconcile()
	if strings.Contains(g.version.message, "was ignored") {
		t.Errorf("message names an ignored list: %s", g.version.message)
	}
	if n := countBusEvents(rig, a2aBusHopImagesIgnoredReason); n != 0 {
		t.Errorf("%d %s events, want 0", n, a2aBusHopImagesIgnoredReason)
	}
}

// setBusServerPodStatus replaces the server container's status on a rig pod
// that already has one, as started or still waiting on its image.
func setBusServerPodStatus(t *testing.T, rig *walkRig, name, image string, started bool) {
	t.Helper()
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: name}, pod); err != nil {
		t.Fatal(err)
	}
	for i := range pod.Spec.Containers {
		if pod.Spec.Containers[i].Name == a2aNATSServerContainer {
			pod.Spec.Containers[i].Image = image
		}
	}
	if err := rig.cl.Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	cs := corev1.ContainerStatus{Name: a2aNATSServerContainer, Image: image}
	if started {
		cs.State.Running = &corev1.ContainerStateRunning{}
	} else {
		cs.State.Waiting = &corev1.ContainerStateWaiting{Reason: "ImagePullBackOff"}
	}
	pod.Status.ContainerStatuses = []corev1.ContainerStatus{cs}
	if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
}

// countBusEvents counts the queued events naming reason, emptying the queue.
func countBusEvents(rig *walkRig, reason string) int {
	n := 0
	for {
		select {
		case e := <-rig.recorder.Events:
			if strings.Contains(e, reason) {
				n++
			}
		default:
			return n
		}
	}
}

// An ignored hop list leaves the walk on the operator's own hops. Those
// aren't an entry anyone set, so a step that never pulled isn't moved onto
// them by the never-started rule: here the running image, a Docker Hub
// digest that won't pull, is in the operator's repository and is kept.
func TestAnIgnoredHopListIsntTakenAsAnEntryForAStuckStep(t *testing.T) {
	bad := "nats:2.12.15-alpine@sha256:" + strings.Repeat("c", 64)
	rig := hopRenderStuckRig(t, bad, "", "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.14.10=mirror.example/x/nats-hop-2-14-10:2.14.10-alpine")
	if g := rig.reconcile(); g.image != bad {
		t.Fatalf("guard = %+v, want the running %s kept", g, bad)
	}
}

// A server that restarted on the step's image has run it, though it now
// waits on a pull: the image is kept.
func TestAServerThatRestartedOnTheStepImageKeepsIt(t *testing.T) {
	rig := hopRenderStuckRig(t, hopRenderBad21215, hopRenderMirrorPin, hopRenderList(hopRenderFix21215))
	pod := &corev1.Pod{}
	if err := rig.cl.Get(context.Background(), types.NamespacedName{Namespace: "test-ns", Name: "test-agent-a2a-nats-2"}, pod); err != nil {
		t.Fatal(err)
	}
	for i := range pod.Status.ContainerStatuses {
		if pod.Status.ContainerStatuses[i].Name == a2aNATSServerContainer {
			pod.Status.ContainerStatuses[i].LastTerminationState.Terminated = &corev1.ContainerStateTerminated{ExitCode: 1}
		}
	}
	if err := rig.cl.Status().Update(context.Background(), pod); err != nil {
		t.Fatal(err)
	}
	if g := rig.reconcile(); g.image != hopRenderBad21215 {
		t.Fatalf("guard = %+v, want the running %s kept", g, hopRenderBad21215)
	}
}

// With no pod on the step's image, there is nothing to say it never ran: the
// image is kept.
func TestAStepImageNoPodNamesIsKept(t *testing.T) {
	rig := hopRenderStuckRig(t, hopRenderBad21215, hopRenderMirrorPin, hopRenderList(hopRenderFix21215))
	setBusServerPodStatus(t, rig, "test-agent-a2a-nats-2", "mirror.example/x/other:2.12.15-alpine", false)
	if g := rig.reconcile(); g.image != hopRenderBad21215 {
		t.Fatalf("guard = %+v, want the running %s kept", g, hopRenderBad21215)
	}
}

// The last step renders the operator's own image, which the guard decides:
// a hop entry for that version doesn't replace it, and an ignored hop list
// isn't named there, since hop images no longer apply.
func TestTheLastStepIsLeftToTheGuard(t *testing.T) {
	bad := "mirror.example/x/nats:2.14.10-alpine@sha256:" + strings.Repeat("d", 64)
	for _, tc := range []struct{ name, hops string }{
		{"entry", "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.12.15=mirror.example/x/nats-hop-2-12-15:2.12.15-alpine,2.14.10=mirror.example/x/nats-hop-2-14-10:2.14.10-alpine"},
		{"ignored", "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rig := newWalkRig(t, 3, "2.12.15", bad, recJSON("2.14.10"))
			t.Setenv(a2aNATSImageEnvVar, hopRenderMirrorPin)
			t.Setenv(a2aNATSHopImagesEnvVar, tc.hops)
			setBusServerPod(t, rig, "test-agent-a2a-nats-0", "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine", true)
			setBusServerPod(t, rig, "test-agent-a2a-nats-1", "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine", true)
			setBusServerPod(t, rig, "test-agent-a2a-nats-2", bad, false)
			unreadBusServers(rig, "test-agent-a2a-nats-2")
			v, _ := parseA2ABusServerVersion("2.14.10")
			rig.poller.r.busWalkProgress.Store(rig.agent().UID, &a2aBusWalkProgress{Hop: v, Stepped: true, StepAt: rig.clock})
			g := rig.reconcile()
			if g.image == "mirror.example/x/nats-hop-2-14-10:2.14.10-alpine" {
				t.Fatalf("guard = %+v, want the hop entry not rendered on the last step", g)
			}
			if strings.Contains(g.version.message, "was ignored") {
				t.Errorf("last step's message names the hop list: %s", g.version.message)
			}
		})
	}
}

// The ignored-list Warning is kept per PlatformAgent: each is told once.
func TestTheIgnoredHopListWarningIsPerPlatformAgent(t *testing.T) {
	rig := newWalkRig(t, 3, "2.11.17", busWalkImage21117, recJSON("2.11.17"))
	r := rig.poller.r
	a := rig.agent()
	b := a.DeepCopy()
	b.UID = "other-uid"
	err := errors.New("A2A_NATS_HOP_IMAGES lists 2 versions")
	countBusEvents(rig, a2aBusHopImagesIgnoredReason)
	r.warnA2ABusHopsIgnored(a, err)
	r.warnA2ABusHopsIgnored(b, err)
	r.warnA2ABusHopsIgnored(a, err)
	if n := countBusEvents(rig, a2aBusHopImagesIgnoredReason); n != 2 {
		t.Errorf("%d warnings for two PlatformAgents told three times, want 2", n)
	}
	r.forgetA2ABusWalk(a)
	if _, ok := r.busHopsIgnoredWarned.Load(a.UID); ok {
		t.Error("forgetting the walk kept the ignored-list warning")
	}
}

// A mirrored bus running a step, with A2A_NATS_HOP_IMAGES ignored, keeps the
// image it runs: the operator's own hop for that version, a Docker Hub image
// an air-gapped install can't pull, would roll servers that run onto it.
func TestAnIgnoredHopListDoesntRespellARunningMirroredStep(t *testing.T) {
	running := "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine"
	rig := newWalkRig(t, 3, "2.12.15", running, recJSON("2.12.15"))
	t.Setenv(a2aNATSImageEnvVar, hopRenderMirrorPin)
	t.Setenv(a2aNATSHopImagesEnvVar, "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.14.10=mirror.example/x/nats-hop-2-14-10:2.14.10-alpine")
	for i := 0; i < 3; i++ {
		if g := rig.reconcile(); g.image != running {
			t.Fatalf("pass %d: guard = %+v, want the running %s kept", i, g, running)
		}
	}
}

// With the list ignored, a step the StatefulSet doesn't name yet (it still
// names the previous version mid-roll) takes the operator's own hop, as
// before: there is no image of that version to keep.
func TestAnIgnoredHopListStillRendersTheOperatorsHopForANewStep(t *testing.T) {
	running := "mirror.example/x/nats-hop-2-11-17:2.11.17-alpine"
	rig := newWalkRig(t, 3, "2.11.17", running, recJSON("2.12.15"))
	t.Setenv(a2aNATSImageEnvVar, hopRenderMirrorPin)
	t.Setenv(a2aNATSHopImagesEnvVar, "2.11.17="+running)
	if g := rig.reconcile(); g.image != busWalkImage21215 {
		t.Fatalf("guard = %+v, want the operator's own 2.12.15 hop %s", g, busWalkImage21215)
	}
}

// An ignored list keeps only a running image the list itself, or the
// operator's own registry, names: one edited onto the StatefulSet from
// elsewhere is replaced, as with a list that reads.
func TestAnIgnoredHopListDoesntKeepAForeignStepImage(t *testing.T) {
	foreign := "evil.example/nats:2.12.15-alpine"
	rig := newWalkRig(t, 3, "2.12.15", foreign, recJSON("2.12.15"))
	t.Setenv(a2aNATSImageEnvVar, hopRenderMirrorPin)
	t.Setenv(a2aNATSHopImagesEnvVar, "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.14.10=mirror.example/x/nats-hop-2-14-10:2.14.10-alpine")
	if g := rig.reconcile(); g.image == foreign {
		t.Fatalf("guard = %+v, want the foreign %s replaced", g, foreign)
	}
}

// The last step renders the operator's own image: an ignored list doesn't
// make the walk keep another image of that version.
func TestAnIgnoredHopListDoesntKeepAnImageOnTheLastStep(t *testing.T) {
	other := "mirror.example/x/nats-hop-2-14-10:2.14.10-alpine"
	rig := newWalkRig(t, 3, "2.14.10", other, recJSON("2.14.10"))
	t.Setenv(a2aNATSImageEnvVar, hopRenderMirrorPin)
	t.Setenv(a2aNATSHopImagesEnvVar, "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.14.10="+other)
	v, _ := parseA2ABusServerVersion("2.14.10")
	rig.poller.r.busWalkProgress.Store(rig.agent().UID, &a2aBusWalkProgress{Hop: v, Stepped: true, StepAt: rig.clock})
	if g := rig.reconcile(); g.image == other {
		t.Fatalf("guard = %+v, want the operator's own image, not %s", g, other)
	}
}

// The ignored-list Warning says running step images are kept.
func TestTheIgnoredHopListNoteSaysRunningImagesAreKept(t *testing.T) {
	if msg := a2aBusHopsIgnoredNote(errors.New("x")); !strings.Contains(msg, "the image the StatefulSet names for a step is kept when the list or the operator's registry names its repository") {
		t.Errorf("note = %q, want it to say which running image is kept", msg)
	}
}

// With a hop list that reads, an image of the step's version edited into the
// StatefulSet from a foreign repository isn't kept: the step's entry is
// rendered. Only an ignored list keeps whatever runs.
func TestAValidHopListStillReplacesAForeignStepImage(t *testing.T) {
	foreign := "registry.example/y/nats:2.12.15-alpine"
	rig := newWalkRig(t, 3, "2.12.15", foreign, recJSON("2.12.15"))
	t.Setenv(a2aNATSImageEnvVar, hopRenderMirrorPin)
	t.Setenv(a2aNATSHopImagesEnvVar, hopRenderList("mirror.example/x/nats-hop-2-12-15:2.12.15-alpine"))
	if g := rig.reconcile(); g.image != "mirror.example/x/nats-hop-2-12-15:2.12.15-alpine" {
		t.Fatalf("guard = %+v, want the step's entry rendered over the foreign %s", g, foreign)
	}
}

// The operator's registry path keeps only images directly under it, as the
// chart and make mirror-images lay out hop images: one nested deeper is
// someone else's, and is replaced while the list is ignored.
func TestAnIgnoredHopListDoesntKeepAnImageNestedUnderTheRegistryPath(t *testing.T) {
	nested := "mirror.example/x/other/nats:2.12.15-alpine"
	rig := newWalkRig(t, 3, "2.12.15", nested, recJSON("2.12.15"))
	t.Setenv(a2aNATSImageEnvVar, hopRenderMirrorPin)
	t.Setenv(a2aNATSHopImagesEnvVar, "2.11.17=mirror.example/x/nats-hop-2-11-17:2.11.17-alpine,2.14.10=mirror.example/x/nats-hop-2-14-10:2.14.10-alpine")
	if g := rig.reconcile(); g.image == nested {
		t.Fatalf("guard = %+v, want the nested %s replaced", g, nested)
	}
}
