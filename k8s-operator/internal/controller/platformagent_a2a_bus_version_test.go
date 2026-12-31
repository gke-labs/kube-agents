package controller

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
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
		"nats@sha256:0000000000000000000000000000000000000000000000000000000000000000", // a digest it doesn't know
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
	d := guardA2ABusImage(guardImage211, guardRecord(t, "2.14.10"), nil, guardImage214)
	if d.Image != guardImage214 || d.Refused != a2aBusImageOlder {
		t.Fatalf("decision = %+v, want the running 2.14.10 image kept, refused as older", d)
	}
	d = guardA2ABusImage(guardImage211, guardRecord(t, "2.14.10"), nil, "")
	if d.Image != "" || d.Refused != a2aBusImageOlder {
		t.Fatalf("no StatefulSet: %+v, want held (no image), refused as older", d)
	}
}

// An image at or above the record is applied as it is, and one above it is
// recorded before the roll that starts it.
func TestTheGuardPassesASameOrNewerImage(t *testing.T) {
	d := guardA2ABusImage(guardImage211, guardRecord(t, "2.11.17"), nil, guardImage211)
	if d.Image != guardImage211 || d.Refused != "" || d.Record != nil {
		t.Errorf("same version: %+v, want applied as is and nothing to record", d)
	}
	d = guardA2ABusImage(guardImage211, guardRecord(t, "2.10.29"), nil, guardImage210)
	if d.Image != guardImage211 || d.Refused != "" || d.Record == nil || d.Record.Version.String() != "2.11.17" {
		t.Errorf("newer: %+v, want applied and recorded as 2.11.17", d)
	}
}

// With no record (a fresh install, or one from before the guard), the image
// is applied as it is, and a versioned one is recorded.
func TestTheGuardWithNoRecord(t *testing.T) {
	d := guardA2ABusImage(guardImage210, nil, nil, "")
	if d.Image != guardImage210 || d.Refused != "" || d.Record == nil || d.Record.Version.String() != "2.10.29" {
		t.Errorf("versioned image, no record: %+v", d)
	}
	d = guardA2ABusImage("mirror/nats:stable", nil, nil, "")
	if d.Image != "mirror/nats:stable" || d.Refused != "" || d.Record != nil {
		t.Errorf("unversioned image, no record: %+v, want applied, nothing recorded", d)
	}
}

// An image whose tag doesn't say its version can't be checked against the
// record, so once there is one it isn't applied: the running image stays.
func TestTheGuardKeepsTheRunningImageOverAnUnversionedOne(t *testing.T) {
	d := guardA2ABusImage("nats:latest", guardRecord(t, "2.11.17"), nil, guardImage211)
	if d.Image != guardImage211 || d.Refused != a2aBusImageUnversioned {
		t.Errorf("decision = %+v, want the running image kept, refused as unversioned", d)
	}
	// From another repository the running image isn't the operator's to keep
	// either: the StatefulSet is held, and the bus runs on untouched.
	d = guardA2ABusImage("mirror/nats:stable", guardRecord(t, "2.11.17"), nil, guardImage211)
	if d.Image != "" || d.Refused != a2aBusImageUnversioned {
		t.Errorf("another repository: %+v, want held, refused as unversioned", d)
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
	return newGuardRigWith(t, want, raw, live, nil, nil)
}

// newGuardRigWith is newGuardRig, with setup applied to the PlatformAgent
// before the first reconcile and change applied to it, beside the record,
// before the reconcile under test; either may be nil.
func newGuardRigWith(t *testing.T, want, raw, live string, setup, change func(*agentv1alpha1.PlatformAgent)) *guardRig {
	t.Helper()
	t.Setenv(a2aNATSExporterImageEnvVar, "mirror.example/prometheus-nats-exporter:0.20.3")
	agent := a2aTestAgent()
	if setup != nil {
		setup(agent)
	}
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
		// The bus the live operator started: a running server per replica,
		// each reporting live's version from its /varz, so the guard's read
		// of the servers sees what a real bus would.
		liveV, _ := a2aBusImageVersion(live)
		sts := &appsv1.StatefulSet{}
		if err := g.cl.Get(context.Background(), types.NamespacedName{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); err != nil {
			t.Fatal(err)
		}
		for i := 0; i < int(busServers(sts)); i++ {
			pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Namespace: agent.Namespace, Name: sts.Name + "-" + strconv.Itoa(i), Labels: map[string]string{"app": a2aNATSName(agent)},
				OwnerReferences: []metav1.OwnerReference{*metav1.NewControllerRef(sts, appsv1.SchemeGroupVersion.WithKind("StatefulSet"))}}}
			if err := g.cl.Create(context.Background(), pod); err != nil {
				t.Fatal(err)
			}
			pod.Status.Phase = corev1.PodRunning
			if err := g.cl.Status().Update(context.Background(), pod); err != nil {
				t.Fatal(err)
			}
		}
		r.busVarz = func(_ context.Context, _ *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
			return a2aBusVarz{Name: pod.Name, Version: liveV.String()}, nil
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
	if change != nil {
		change(agent)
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

// An unreadable record doesn't stop the A2A reconcile: with no bus to keep,
// the StatefulSet is held and the condition names the annotation.
func TestAnUnreadableRecordHoldsTheBusAndSaysWhy(t *testing.T) {
	g := newGuardRig(t, guardImage211, "not json", "")
	if images := g.busImages(t); images != nil {
		t.Fatalf("bus StatefulSet applied on %v past an unreadable record", images)
	}
	if !strings.Contains(g.state.busImageHeld, a2aBusVersionAnnotation) {
		t.Errorf("held message %q, want the annotation named", g.state.busImageHeld)
	}
}

// With no record (lost with a re-created PlatformAgent, or stripped), the
// guard still compares against the server the bus StatefulSet runs: an older
// image isn't applied over it, and the live version becomes the record.
func TestWithNoRecordTheGuardStillKeepsANewerLiveBus(t *testing.T) {
	d := guardA2ABusImage(guardImage210, nil, nil, guardImage211)
	if d.Image != guardImage211 || d.Refused != a2aBusImageOlder || d.Record == nil || d.Record.Version.String() != "2.11.17" {
		t.Errorf("decision = %+v, want the live 2.11.17 kept and recorded", d)
	}
	d = guardA2ABusImage(guardImage211, nil, nil, guardImage210)
	if d.Image != guardImage211 || d.Refused != "" || d.Record == nil || d.Record.Version.String() != "2.11.17" {
		t.Errorf("upgrade with no record: %+v, want applied and recorded as 2.11.17", d)
	}
}

// The live image is kept only when it is the operator's own repository with a
// version at or above the record: a StatefulSet edited to another image is not
// re-applied while the bus is held, the StatefulSet is held instead.
func TestTheGuardKeepsOnlyAPlausibleLiveImage(t *testing.T) {
	for name, live := range map[string]string{
		"another repository": "attacker.example/nats:2.14.10",
		"unversioned":        "nats:latest",
		"older than record":  guardImage211,
	} {
		d := guardA2ABusImage(guardImage211, guardRecord(t, "2.14.10"), nil, live)
		if d.Image != "" || d.Refused != a2aBusImageOlder {
			t.Errorf("%s (%s): %+v, want the StatefulSet held", name, live, d)
		}
	}
	d := guardA2ABusImage("mirror.example:5000/nats:2.11.17-alpine", guardRecord(t, "2.14.10"), nil, "mirror.example:5000/nats:2.14.10-alpine@sha256:abc")
	if d.Image != "mirror.example:5000/nats:2.14.10-alpine@sha256:abc" {
		t.Errorf("same mirrored repository: %+v, want the live image kept", d)
	}
}

// An unreadable record is a refusal, not a failed reconcile: the rest of the
// A2A stack keeps reconciling, and the bus stays as it is.
func TestAnUnreadableRecordHoldsOnlyTheBus(t *testing.T) {
	d := guardA2ABusImage(guardImage211, nil, errors.New("bad"), guardImage211)
	if d.Image != guardImage211 || d.Refused != a2aBusRecordUnreadable || d.Record != nil {
		t.Errorf("decision = %+v, want the live image kept, refused as unreadable, nothing written", d)
	}
	d = guardA2ABusImage(guardImage211, nil, errors.New("bad"), "")
	if d.Image != "" || d.Refused != a2aBusRecordUnreadable {
		t.Errorf("no StatefulSet: %+v, want held", d)
	}
}

// A reference by digest alone has no tag to read, but a digest this operator
// pins says its version: an install that pins its bus image by digest alone
// isn't refused. The current pin's entry comes from defaultA2ANATSImage itself,
// so a bump of the pin can't leave the table behind.
func TestTheCurrentPinsDigestSaysItsVersion(t *testing.T) {
	ref, digest, ok := strings.Cut(defaultA2ANATSImage, "@")
	if !ok {
		t.Fatalf("defaultA2ANATSImage %q has no digest", defaultA2ANATSImage)
	}
	want, ok := a2aBusImageVersion(ref)
	if !ok {
		t.Fatalf("defaultA2ANATSImage %q has no version in its tag", defaultA2ANATSImage)
	}
	got, ok := a2aBusImageVersion("mirror.example/nats@" + digest)
	if !ok || got != want {
		t.Errorf("the current pin's digest alone reads as %v, %v; want %s", got, ok, want)
	}
	d := guardA2ABusImage("mirror.example/nats@"+digest, &a2aBusVersionRecord{Version: want}, nil, "")
	if d.Refused != "" {
		t.Errorf("the current pin by digest alone was refused: %+v", d)
	}
	// An earlier pin keeps its entry after the pin moves on.
	if v, ok := a2aBusImageVersion("nats@sha256:b83efabe3e7def1e0a4a31ec6e078999bb17c80363f881df35edc70fcb6bb927"); !ok || v.String() != "2.10.29" {
		t.Errorf("2.10.29's digest reads as %v, %v", v, ok)
	}
	if v, ok := a2aBusImageVersion("nats@sha256:311da47e2f31c26e99c623cd78d486a1e8ab039c49b32652770bb91a4f70512e"); !ok || v.String() != "2.14.10" {
		t.Errorf("2.14.10's digest reads as %v, %v", v, ok)
	}
}

// An unknown digest alone is refused once there is a record, and the message
// says how to fix it: put the version tag in front of the digest.
func TestAnUnversionedImageMessageSaysHowToFixIt(t *testing.T) {
	want := "mirror.example/nats@sha256:0000000000000000000000000000000000000000000000000000000000000000"
	d := guardA2ABusImage(want, guardRecord(t, "2.11.17"), nil, "")
	msg := a2aBusImageHeldMessage(want, d, guardRecord(t, "2.11.17"), nil)
	if !strings.Contains(msg, "mirror.example/nats:2.11.17-alpine@sha256:") {
		t.Errorf("message %q, want the tagged form of the same reference as the fix", msg)
	}
	if strings.Contains(msg, "rollingUpdate.partition") {
		t.Errorf("message %q names the never-pulled fix-up, which is only for an older image", msg)
	}
}

// An install upgraded to the guard whose bus already runs the operator's own
// version has no record and nothing newer to roll to: the live version is
// recorded all the same, on the first reconcile. Found on a live run, where an
// unchanged image left the record unwritten.
func TestAnExistingBusIsRecordedWithoutARoll(t *testing.T) {
	d := guardA2ABusImage(guardImage210, nil, nil, guardImage210)
	if d.Image != guardImage210 || d.Refused != "" || d.Record == nil || d.Record.Version.String() != "2.10.29" {
		t.Errorf("decision = %+v, want applied as is and 2.10.29 recorded", d)
	}
	g := newGuardRig(t, guardImage210, "", guardImage210)
	if !g.stsApplied || g.stsRec == nil || g.stsRec.Version.String() != "2.10.29" {
		t.Errorf("applied %v, record at the apply %+v; want 2.10.29 recorded before it", g.stsApplied, g.stsRec)
	}
}

// The held message names one image when the kept and refused ones are the same,
// and the unreadable record's message names the annotation once.
func TestTheHeldMessageReadsCleanly(t *testing.T) {
	d := guardA2ABusImage(guardImage211, nil, errors.New("invalid character"), guardImage211)
	msg := a2aBusImageHeldMessage(guardImage211, d, nil, errors.New("invalid character"))
	if strings.Count(msg, guardImage211) != 1 {
		t.Errorf("message names the image %d times: %s", strings.Count(msg, guardImage211), msg)
	}
	if strings.Count(msg, a2aBusVersionAnnotation) > 2 {
		t.Errorf("message repeats the annotation: %s", msg)
	}
}

// Docker Hub's official images have several spellings of one repository: the
// chart renders docker.io/library/nats, the operator's built-in default is
// nats. The guard compares repositories, so they must compare equal, or a
// newer live bus in one spelling isn't kept against an older image in the other.
func TestDockerHubSpellingsAreOneRepository(t *testing.T) {
	for _, image := range []string{
		"nats:2.11.17-alpine",
		"library/nats:2.11.17-alpine",
		"docker.io/nats:2.11.17-alpine",
		"docker.io/library/nats:2.11.17-alpine@sha256:abc",
		"index.docker.io/library/nats:2.11.17-alpine",
		"registry-1.docker.io/library/nats",
	} {
		if got := a2aBusImageRepository(image); got != a2aBusImageRepository("nats") {
			t.Errorf("a2aBusImageRepository(%q) = %q, want %q", image, got, a2aBusImageRepository("nats"))
		}
	}
	for _, image := range []string{"mirror.example:5000/nats:2.11.17", "mirror.example/library/nats", "ghcr.io/nats-io/nats"} {
		if a2aBusImageRepository(image) == a2aBusImageRepository("nats") {
			t.Errorf("%q compared equal to Docker Hub's nats", image)
		}
	}
	// With no record, an older built-in default isn't applied over a newer
	// bus the chart's spelling rendered.
	d := guardA2ABusImage(guardImage210, nil, nil, "docker.io/library/nats:2.11.17-alpine@sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00")
	if d.Refused != a2aBusImageOlder || d.Image == "" || d.Record == nil || d.Record.Version.String() != "2.11.17" {
		t.Errorf("decision = %+v, want the live 2.11.17 kept and recorded", d)
	}
}
