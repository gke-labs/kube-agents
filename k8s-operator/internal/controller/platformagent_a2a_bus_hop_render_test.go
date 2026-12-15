package controller

import (
	"context"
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

// A hop list that names other versions is ignored for the operator's own:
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
	for _, want := range []string{a2aNATSHopImagesEnvVar, "was ignored", "lists 2 versions", "the operator's own hops"} {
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
