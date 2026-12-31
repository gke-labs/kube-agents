package controller

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/tools/record"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// Against a real API server, each way the research found a one-to-three run
// could start on servers below 2.12.8 before the floor: nothing on the start
// path read the servers, and the walk's and roll's holds read only the
// version record, which these leave out. The bus StatefulSet, its server pod
// and the PlatformAgent are real objects; the server's /varz answer comes
// through the reconciler's busVarz seam, as in the walk's tests, since
// envtest runs no pods. Each case checks that the old ladder held nothing
// (no walk, no roll), then that the floor holds the start, writes no run to
// the API server, and names the server and its version; and that the
// default walk, its servers on the operator's own version, starts the run.
func TestTheGrowFloorHoldsEveryPathToAGrowOnOldServersEnvtest(t *testing.T) {
	cl, scheme := startEnvtest(t)
	ctx := context.Background()
	const oldRepoImage = "registry.example/mirror/nats:2.11.17-alpine"
	for i, c := range []struct {
		name string
		// pin is A2A_NATS_IMAGE, "" for the operator's own.
		pin string
		// image is the bus StatefulSet's server image.
		image string
		// record is the version record annotation, "" for none.
		record string
		// version is what the server's /varz reports; unread fails the read.
		version string
		unread  bool
		// settled marks a read of the servers on the record (the walk done).
		settled bool
		// held is what the message must name; "" when the run starts.
		held string
	}{
		{name: "pinned at 2.11.17", pin: busWalkImage21117, image: busWalkImage21117, record: recJSON("2.11.17"), version: "2.11.17",
			held: "test-agent-a2a-nats-0 runs NATS server 2.11.17"},
		{name: "pinned at 2.12.7", pin: "nats:2.12.7-alpine", image: "nats:2.12.7-alpine", record: recJSON("2.12.7"), version: "2.12.7",
			held: "test-agent-a2a-nats-0 runs NATS server 2.12.7"},
		{name: "first pass after an upgrade from a release with no record", image: busWalkImage21017, version: "2.10.29",
			held: "test-agent-a2a-nats-0 runs NATS server 2.10.29"},
		{name: "no record, an older image from another repository", image: oldRepoImage, version: "2.11.17",
			held: "test-agent-a2a-nats-0 runs NATS server 2.11.17"},
		{name: "an unreadable record", image: busWalkImage21117, record: "not a record", version: "2.11.17",
			held: "test-agent-a2a-nats-0 runs NATS server 2.11.17"},
		{name: "the server doesn't answer", pin: busWalkImage21215, image: busWalkImage21215, record: recJSON("2.12.15"), unread: true,
			held: "the NATS server version of test-agent-a2a-nats-0 could not be read"},
		{name: "the default walk, on the operator's own version", image: defaultA2ANATSImage, record: recJSON("2.14.11"), version: "2.14.11", settled: true},
	} {
		t.Run(c.name, func(t *testing.T) {
			t.Setenv(operatorImageEnvVar, "registry.example/operator:v1")
			t.Setenv(a2aNATSImageEnvVar, c.pin)
			t.Setenv(a2aNATSHopImagesEnvVar, "")
			ns := fmt.Sprintf("grow-floor-%d", i)
			if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
				t.Fatal(err)
			}
			agent := a2aTestAgent()
			agent.Namespace = ns
			agent.Spec.Harness = &agentv1alpha1.HarnessSpec{ProjectID: envtestHarnessProject, Location: envtestHarnessLocation, ClusterName: envtestHarnessCluster,
				Tuning: &agentv1alpha1.TuningSpec{BusReplicas: ptr.To(3)}}
			if c.record != "" {
				agent.Annotations = map[string]string{a2aBusVersionAnnotation: c.record}
			}
			if err := cl.Create(ctx, agent); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = cl.Delete(context.Background(), agent) })
			agent.Status.BusReplicas = 1
			setBusProvisionedCondition(agent, true, "provision-job", metav1.Now())
			if err := cl.Status().Update(ctx, agent); err != nil {
				t.Fatal(err)
			}

			rec := record.NewFakeRecorder(16)
			r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: rec, busStreamState: emptyBusStreams}
			sts := buildA2ANATSStatefulSet(agent, "h")
			setA2ABusServerImage(sts, c.image)
			if err := r.applyManaged(ctx, agent, sts); err != nil {
				t.Fatalf("applying the bus StatefulSet: %v", err)
			}
			if err := cl.Get(ctx, client.ObjectKeyFromObject(sts), sts); err != nil {
				t.Fatal(err)
			}
			if *sts.Spec.Replicas != 1 {
				t.Fatalf("the bus StatefulSet renders %d servers, want 1", *sts.Spec.Replicas)
			}
			// Settled, as the StatefulSet controller reports a finished roll
			// (envtest runs no controllers).
			sts.Status = appsv1.StatefulSetStatus{ObservedGeneration: sts.Generation, Replicas: 1, ReadyReplicas: 1, UpdatedReplicas: 1,
				CurrentRevision: "rev-1", UpdateRevision: "rev-1"}
			if err := cl.Status().Update(ctx, sts); err != nil {
				t.Fatal(err)
			}
			pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
				Name: sts.Name + "-0", Namespace: ns, Labels: map[string]string{"app": a2aNATSName(agent)},
				OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(sts, appsv1.SchemeGroupVersion.WithKind("StatefulSet"))},
			}, Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: a2aNATSServerContainer, Image: c.image}}}}
			if err := cl.Create(ctx, pod); err != nil {
				t.Fatal(err)
			}
			pod.Status.Phase, pod.Status.PodIP = corev1.PodRunning, "10.0.0.1"
			if err := cl.Status().Update(ctx, pod); err != nil {
				t.Fatal(err)
			}
			var asked []string
			r.busVarz = func(_ context.Context, _ *agentv1alpha1.PlatformAgent, p *corev1.Pod) (a2aBusVarz, error) {
				asked = append(asked, p.Name)
				if c.unread {
					return a2aBusVarz{}, errors.New("connection refused")
				}
				return a2aBusVarz{Name: p.Name, Version: c.version}, nil
			}
			stored := func() *agentv1alpha1.PlatformAgent {
				t.Helper()
				a := &agentv1alpha1.PlatformAgent{}
				if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), a); err != nil {
					t.Fatal(err)
				}
				return a
			}
			live := stored()
			if c.settled {
				r.busServersSettled.Store(live.UID, true)
			}
			// What the ladder held before the floor: nothing on these paths.
			if r.a2aBusWalking(live) {
				t.Fatal("the walk holds this start; the case would prove nothing about the floor")
			}
			if msg, _ := r.a2aBusRollInFlightForStart(ctx, live, 1, 3); msg != "" {
				t.Fatalf("the roll holds this start (%q); the case would prove nothing about the floor", msg)
			}

			held, err := r.resolveA2ABusReplicasHeld(ctx, live)
			if err != nil {
				t.Fatal(err)
			}
			if len(asked) == 0 {
				t.Error("the server's /varz was never read")
			}
			after := stored().Status.BusMigration
			if c.held == "" {
				if held != "" {
					t.Fatalf("held: %q", held)
				}
				if after == nil || busMigrationLeg(after.Leg) != busMigrationGrow {
					t.Fatalf("no one-to-three run persisted: %+v", after)
				}
				return
			}
			if live.Status.BusMigration != nil || after != nil {
				t.Fatalf("a one-to-three run started: in the pass %+v, stored %+v", live.Status.BusMigration, after)
			}
			if !strings.Contains(held, c.held) || !strings.Contains(held, "2.12.8") {
				t.Fatalf("message %q, want it to name %q and the floor", held, c.held)
			}
			select {
			case e := <-rec.Events:
				if !strings.Contains(e, a2aBusGrowHeldReason) || !strings.Contains(e, c.held) {
					t.Errorf("event %q", e)
				}
			default:
				t.Error("no Warning Event for the hold")
			}
		})
	}
}
