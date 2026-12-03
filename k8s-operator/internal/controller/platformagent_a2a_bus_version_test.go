package controller

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The bus image's server version, read from its tag: the official images
// and their mirrors keep a tag that starts with the version
// (2.11.17-alpine@sha256:...), whatever registry prefix a mirror adds.
func TestTheBusImageVersionComesFromItsTag(t *testing.T) {
	for image, want := range map[string]string{
		"nats:2.10.29-alpine@sha256:b83efabe3e7def1e0a4a31ec6e078999bb17c80363f881df35edc70fcb6bb927": "2.10.29",
		"registry.example.com:5000/mirror/nats:2.14.10-alpine":                                        "2.14.10",
		"docker.io/library/nats:2.11.17":                                                              "2.11.17",
		"nats:2.12.15-alpine3.22":                                                                     "2.12.15",
	} {
		v, ok := a2aBusImageVersion(image)
		if !ok || v.String() != want {
			t.Errorf("a2aBusImageVersion(%q) = %v, %v; want %s", image, v, ok, want)
		}
	}
	for _, image := range []string{
		"nats@sha256:b83efabe3e7def1e0a4a31ec6e078999bb17c80363f881df35edc70fcb6bb927",
		"nats:latest",
		"nats:alpine",
		"nats",
		"registry.example.com:5000/nats",
		"nats:2.11",
	} {
		if v, ok := a2aBusImageVersion(image); ok {
			t.Errorf("a2aBusImageVersion(%q) = %v; want no version", image, v)
		}
	}
}

func TestBusServerVersionsOrder(t *testing.T) {
	for _, c := range []struct {
		a, b string
		less bool
	}{
		{"2.10.29", "2.11.17", true},
		{"2.11.17", "2.10.29", false},
		{"2.9.30", "2.10.1", true},
		{"2.14.10", "2.14.10", false},
		{"2.14.9", "2.14.10", true},
	} {
		a, okA := parseA2ABusServerVersion(c.a)
		b, okB := parseA2ABusServerVersion(c.b)
		if !okA || !okB {
			t.Fatalf("parse %s / %s failed", c.a, c.b)
		}
		if got := a.Less(b); got != c.less {
			t.Errorf("%s < %s = %v, want %v", c.a, c.b, got, c.less)
		}
	}
}

const (
	guardImage210 = "nats:2.10.29-alpine@sha256:b83efabe3e7def1e0a4a31ec6e078999bb17c80363f881df35edc70fcb6bb927"
	guardImage211 = "nats:2.11.17-alpine@sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00"
	guardImage214 = "nats:2.14.10-alpine"
)

func guardRecord(t *testing.T, version string) *a2aBusVersionRecord {
	t.Helper()
	v, ok := parseA2ABusServerVersion(version)
	if !ok {
		t.Fatalf("bad version %s", version)
	}
	return &a2aBusVersionRecord{Version: v}
}

// The guard never applies an older server than the bus has run: an operator
// rolled back a release keeps the image the bus already runs instead of
// starting an older server on stores a newer one wrote, and with none
// running it holds the StatefulSet.
func TestTheGuardKeepsANewerBus(t *testing.T) {
	d := guardA2ABusImage(guardImage211, guardRecord(t, "2.14.10"), guardImage214)
	if d.Image != guardImage214 || d.Refused != a2aBusImageOlder {
		t.Fatalf("decision = %+v, want the running 2.14.10 image kept, refused as older", d)
	}
	d = guardA2ABusImage(guardImage211, guardRecord(t, "2.14.10"), "")
	if d.Image != "" || d.Refused != a2aBusImageOlder {
		t.Fatalf("no StatefulSet: %+v, want held (no image), refused as older", d)
	}
}

// An image at or above the record is applied as it is, and one above it is
// recorded before the roll that starts it.
func TestTheGuardPassesASameOrNewerImage(t *testing.T) {
	d := guardA2ABusImage(guardImage211, guardRecord(t, "2.11.17"), guardImage211)
	if d.Image != guardImage211 || d.Refused != "" || d.Record != nil {
		t.Errorf("same version: %+v, want applied as is and nothing to record", d)
	}
	d = guardA2ABusImage(guardImage211, guardRecord(t, "2.10.29"), guardImage210)
	if d.Image != guardImage211 || d.Refused != "" || d.Record == nil || d.Record.Version.String() != "2.11.17" {
		t.Errorf("newer: %+v, want applied and recorded as 2.11.17", d)
	}
}

// With no record (a fresh install, or one from before the guard), the image
// is applied as it is, and a versioned one is recorded.
func TestTheGuardWithNoRecord(t *testing.T) {
	d := guardA2ABusImage(guardImage210, nil, "")
	if d.Image != guardImage210 || d.Refused != "" || d.Record == nil || d.Record.Version.String() != "2.10.29" {
		t.Errorf("versioned image, no record: %+v", d)
	}
	d = guardA2ABusImage("mirror/nats:stable", nil, "")
	if d.Image != "mirror/nats:stable" || d.Refused != "" || d.Record != nil {
		t.Errorf("unversioned image, no record: %+v, want applied, nothing recorded", d)
	}
}

// An image whose tag doesn't say its version can't be checked against the
// record, so once there is one it isn't applied: the running image stays.
func TestTheGuardKeepsTheRunningImageOverAnUnversionedOne(t *testing.T) {
	d := guardA2ABusImage("mirror/nats:stable", guardRecord(t, "2.11.17"), guardImage211)
	if d.Image != guardImage211 || d.Refused != a2aBusImageUnversioned {
		t.Errorf("decision = %+v, want the running image kept, refused as unversioned", d)
	}
}

// guardRig reconciles a test agent's A2A objects on a fake client, with the
// bus image env set to want and the record (when rec is set) on the agent.
// beforeBusApply runs when the bus StatefulSet is applied, with the stored
// agent at that moment.
type guardRig struct {
	cl     client.WithWatch
	rec    *record.FakeRecorder
	agent  *agentv1alpha1.PlatformAgent
	state  a2aProvisionState
	stsRec *a2aBusVersionRecord // the record stored when the StatefulSet was applied
	// stsApplied: the reconcile under test applied the bus StatefulSet.
	stsApplied bool
}

// newGuardRig reconciles with the operator's bus image want and the record
// annotation raw ("" for none). When live is set, a first reconcile with live
// as the operator's image has already applied the bus, as the operator before
// this one did; raw then replaces the record that pass wrote.
func newGuardRig(t *testing.T, want, raw, live string) *guardRig {
	t.Helper()
	t.Setenv(a2aNATSExporterImageEnvVar, "mirror.example/prometheus-nats-exporter:0.20.3")
	agent := a2aTestAgent()
	g := &guardRig{agent: agent}
	scheme := setupScheme()
	ssa := fakeServerSideApplyInterceptors()
	capture := false
	g.cl = fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, discordBotSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(interceptor.Funcs{Patch: func(ctx context.Context, cl client.WithWatch, obj client.Object, patch client.Patch, opts ...client.PatchOption) error {
			if sts, ok := obj.(*appsv1.StatefulSet); ok && capture && sts.Name == a2aNATSName(agent) {
				capture = false
				stored := &agentv1alpha1.PlatformAgent{}
				if err := cl.Get(ctx, client.ObjectKeyFromObject(agent), stored); err != nil {
					return err
				}
				g.stsRec, _ = a2aBusVersionRecordOf(stored)
				g.stsApplied = true
			}
			return ssa.Patch(ctx, cl, obj, patch, opts...)
		}}).Build()
	g.rec = record.NewFakeRecorder(256)
	r := &PlatformAgentReconciler{Client: g.cl, Scheme: scheme, Recorder: g.rec, OperatorNamespace: agent.Namespace}
	if live != "" {
		t.Setenv(a2aNATSImageEnvVar, live)
		if _, err := r.reconcileA2A(context.Background(), agent, homeChannelRecord{}); err != nil {
			t.Fatal(err)
		}
		if got := g.busImages(t); len(got) == 0 || got[0] != live {
			t.Fatalf("setup: bus on %v, want %s", got, live)
		}
		for len(g.rec.Events) > 0 {
			<-g.rec.Events
		}
	}
	if err := g.cl.Get(context.Background(), client.ObjectKeyFromObject(agent), agent); err != nil {
		t.Fatal(err)
	}
	base := agent.DeepCopy()
	if agent.Annotations == nil {
		agent.Annotations = map[string]string{}
	}
	if raw != "" {
		agent.Annotations[a2aBusVersionAnnotation] = raw
	} else {
		delete(agent.Annotations, a2aBusVersionAnnotation)
	}
	if err := g.cl.Patch(context.Background(), agent, client.MergeFrom(base)); err != nil {
		t.Fatal(err)
	}
	t.Setenv(a2aNATSImageEnvVar, want)
	capture = true
	state, err := r.reconcileA2A(context.Background(), agent, homeChannelRecord{})
	if err != nil {
		t.Fatal(err)
	}
	g.state = state
	return g
}

func (g *guardRig) busImages(t *testing.T) []string {
	t.Helper()
	sts := &appsv1.StatefulSet{}
	if err := g.cl.Get(context.Background(), types.NamespacedName{Namespace: g.agent.Namespace, Name: a2aNATSName(g.agent)}, sts); err != nil {
		if apierrors.IsNotFound(err) {
			return nil
		}
		t.Fatal(err)
	}
	var images []string
	for _, c := range append(sts.Spec.Template.Spec.InitContainers, sts.Spec.Template.Spec.Containers...) {
		if c.Name == "nats" || c.Name == a2aNATSStaleMetaContainer {
			images = append(images, c.Image)
		}
	}
	return images
}

func (g *guardRig) warned(reason string) string {
	for len(g.rec.Events) > 0 {
		e := <-g.rec.Events
		if strings.HasPrefix(e, corev1.EventTypeWarning+" "+reason+" ") {
			return e
		}
	}
	return ""
}

func recordJSON(t *testing.T, version string) string {
	t.Helper()
	raw, err := json.Marshal(guardRecord(t, version))
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

// An operator rolled back a release keeps the newer server the bus runs,
// holds its own image in a condition, and warns.
func TestTheReconcileKeepsTheRunningNewerBus(t *testing.T) {
	g := newGuardRig(t, guardImage211, recordJSON(t, "2.14.10"), guardImage214)
	if !g.stsApplied {
		t.Fatal("the reconcile under test didn't apply the bus StatefulSet, so it proves nothing")
	}
	images := g.busImages(t)
	if len(images) == 0 {
		t.Fatal("no bus server image")
	}
	for _, img := range images {
		if img != guardImage214 {
			t.Errorf("bus on %s, want the running %s kept", img, guardImage214)
		}
	}
	if !strings.Contains(g.state.busImageHeld, "2.11.17") || !strings.Contains(g.state.busImageHeld, "2.14.10") {
		t.Errorf("held message %q, want both versions named", g.state.busImageHeld)
	}
	if e := g.warned(a2aBusImageHeldReason); !strings.Contains(e, "2.14.10") {
		t.Errorf("warning %q, want one naming the recorded version", e)
	}
}

// With no bus StatefulSet to keep, an older image is not applied at all.
func TestTheReconcileHoldsTheBusRatherThanStartAnOlderServer(t *testing.T) {
	g := newGuardRig(t, guardImage211, recordJSON(t, "2.14.10"), "")
	if images := g.busImages(t); images != nil {
		t.Fatalf("bus StatefulSet applied on %v past a newer record", images)
	}
	if !strings.Contains(g.state.busImageHeld, "isn't applied") {
		t.Errorf("held message %q, want it to say the StatefulSet isn't applied", g.state.busImageHeld)
	}
}

// The annotation is anyone's to write who can edit the PlatformAgent, so it
// never chooses the bus image: an image in it is ignored, and a forged
// version can only hold the bus where it is.
func TestTheRecordNeverChoosesTheBusImage(t *testing.T) {
	forged := `{"version":"9.9.9","image":"attacker.example/evil:9.9.9"}`
	g := newGuardRig(t, guardImage211, forged, guardImage211)
	for _, img := range g.busImages(t) {
		if strings.Contains(img, "attacker") {
			t.Fatalf("bus rendered on the annotation's image %s", img)
		}
		if img != guardImage211 {
			t.Errorf("bus on %s, want the running %s kept", img, guardImage211)
		}
	}
	g = newGuardRig(t, guardImage211, forged, "")
	if images := g.busImages(t); images != nil {
		t.Fatalf("bus StatefulSet applied on %v", images)
	}
}

// A newer image is recorded on the agent before the StatefulSet that starts
// it is applied: a rollback in between still finds the record.
func TestTheReconcileRecordsANewerImageBeforeTheRoll(t *testing.T) {
	g := newGuardRig(t, guardImage211, recordJSON(t, "2.10.29"), guardImage210)
	if g.stsRec == nil || g.stsRec.Version.String() != "2.11.17" {
		t.Fatalf("record when the StatefulSet was applied = %+v, want 2.11.17 already recorded", g.stsRec)
	}
	for _, img := range g.busImages(t) {
		if img != guardImage211 {
			t.Errorf("bus on %s, want %s", img, guardImage211)
		}
	}
	if g.state.busImageHeld != "" {
		t.Errorf("held %q on an upgrade", g.state.busImageHeld)
	}
}

// An install that predates the guard gets its record on the first reconcile.
func TestTheReconcileRecordsTheFirstImage(t *testing.T) {
	g := newGuardRig(t, guardImage210, "", "")
	if g.stsRec == nil || g.stsRec.Version.String() != "2.10.29" {
		t.Fatalf("record when the StatefulSet was applied = %+v, want 2.10.29", g.stsRec)
	}
}

// An unreadable record holds the bus's apply rather than drop the guard.
func TestAnUnreadableRecordFailsTheReconcile(t *testing.T) {
	t.Setenv(a2aNATSImageEnvVar, guardImage211)
	agent := a2aTestAgent()
	agent.Annotations = map[string]string{a2aBusVersionAnnotation: "not json"}
	scheme := setupScheme()
	cl := fake.NewClientBuilder().WithScheme(scheme).WithObjects(agent, discordBotSecret(agent)).
		WithStatusSubresource(&agentv1alpha1.PlatformAgent{}).
		WithInterceptorFuncs(fakeServerSideApplyInterceptors()).Build()
	r := &PlatformAgentReconciler{Client: cl, Scheme: scheme, Recorder: record.NewFakeRecorder(64), OperatorNamespace: agent.Namespace}
	if _, err := r.reconcileA2A(context.Background(), agent, homeChannelRecord{}); err == nil || !strings.Contains(err.Error(), a2aBusVersionAnnotation) {
		t.Fatalf("err = %v, want the record named", err)
	}
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, &appsv1.StatefulSet{}); err == nil {
		t.Error("the bus StatefulSet was applied past an unreadable record")
	}
}
