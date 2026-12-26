package controller

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// holdBus is a bus StatefulSet as the hold reads it, with its pods and
// revisions, for the fake client.
type holdBus struct {
	agent *agentv1alpha1.PlatformAgent
	sts   *appsv1.StatefulSet
	objs  []client.Object
}

func newHoldBus(agent *agentv1alpha1.PlatformAgent) *holdBus {
	sts := buildA2ANATSStatefulSet(agent, "h1")
	sts.UID = "sts-uid"
	return &holdBus{agent: agent, sts: sts}
}

func (b *holdBus) owner() []metav1.OwnerReference {
	return []metav1.OwnerReference{{APIVersion: "apps/v1", Kind: "StatefulSet", Name: b.sts.Name, UID: b.sts.UID, Controller: ptr.To(true)}}
}

// revision adds a ControllerRevision whose pod template lists profiles.
// owned false makes it someone else's.
func (b *holdBus) revision(t *testing.T, name, profiles string, owned bool) {
	t.Helper()
	data := map[string]any{"spec": map[string]any{"template": map[string]any{
		"$patch":   "replace",
		"metadata": map[string]any{"annotations": map[string]string{a2aConfigProfilesAnnotation: profiles}},
	}}}
	raw, err := json.Marshal(data)
	if err != nil {
		t.Fatal(err)
	}
	rev := &appsv1.ControllerRevision{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: b.agent.Namespace},
		Data:       runtime.RawExtension{Raw: raw},
	}
	if owned {
		rev.OwnerReferences = b.owner()
	}
	b.objs = append(b.objs, rev)
}

// plainRevision adds a ControllerRevision whose pod template records no
// profile list, as this operator renders every template.
func (b *holdBus) plainRevision(t *testing.T, name string) {
	t.Helper()
	b.objs = append(b.objs, &appsv1.ControllerRevision{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: b.agent.Namespace, OwnerReferences: b.owner()},
		Data:       runtime.RawExtension{Raw: []byte(`{"spec":{"template":{"$patch":"replace","metadata":{}}}}`)},
	})
}

// configSecret adds the bus's config Secret with annotations.
func (b *holdBus) configSecret(annotations map[string]string) {
	b.objs = append(b.objs, &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: a2aNATSConfigSecretName(b.agent), Namespace: b.agent.Namespace, Annotations: annotations},
		Data:       map[string][]byte{a2aNATSConfKey: []byte("conf")},
	})
}

// pod adds the server at ordinal on revision.
func (b *holdBus) pod(ordinal int, revision string, mutate ...func(*corev1.Pod)) {
	pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
		Name: b.sts.Name + "-" + strconv.Itoa(ordinal), Namespace: b.agent.Namespace,
		Labels:          map[string]string{appsv1.ControllerRevisionHashLabelKey: revision},
		OwnerReferences: b.owner(),
	}}
	for _, m := range mutate {
		m(pod)
	}
	b.objs = append(b.objs, pod)
}

func (b *holdBus) client(extra ...client.Object) client.Client {
	objs := append([]client.Object{b.agent, b.sts}, b.objs...)
	return fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(append(objs, extra...)...).
		WithStatusSubresource(&agentv1alpha1.AgentProfile{}).Build()
}

func loadedOrFatal(t *testing.T, c client.Reader, agent *agentv1alpha1.PlatformAgent) a2aLoadedProfiles {
	t.Helper()
	loaded, err := a2aBusLoadedProfiles(context.Background(), c, agent)
	if err != nil {
		t.Fatal(err)
	}
	return loaded
}

func loadedList(l a2aLoadedProfiles) string {
	if l.all {
		return "<all>"
	}
	return encodeA2AConfigProfiles(setNames(l.names))
}

// During an upgrade from the rolling operator, a cluster's revisions still
// carry the lists its servers loaded, and narrow the config Secret's: what
// every server's revision lists, and what the update revision lists for a
// server still to be created. The Secret lists x,y here, all of it confirmed.
func TestAClusterHasLoadedTheProfilesEveryServersRevisionLists(t *testing.T) {
	agent := a2aTestAgentWithBusReplicas(3)
	agent.Status.BusReplicas = 3
	for _, tc := range []struct {
		name  string
		setup func(t *testing.T, b *holdBus)
		want  string
	}{
		{"mid-roll", func(t *testing.T, b *holdBus) {
			b.revision(t, "bus-a", "x", true)
			b.revision(t, "bus-b", "x,y", true)
			b.sts.Status.UpdateRevision = "bus-b"
			b.pod(0, "bus-a")
			b.pod(1, "bus-a")
			b.pod(2, "bus-b")
		}, "x"},
		{"rolled", func(t *testing.T, b *holdBus) {
			b.revision(t, "bus-b", "x,y", true)
			b.sts.Status.UpdateRevision = "bus-b"
			for i := range 3 {
				b.pod(i, "bus-b")
			}
		}, "x,y"},
		{"a server being recreated counts as the update revision", func(t *testing.T, b *holdBus) {
			b.revision(t, "bus-a", "x", true)
			b.revision(t, "bus-b", "x,y", true)
			b.sts.Status.UpdateRevision = "bus-b"
			b.pod(0, "bus-b")
			b.pod(1, "bus-b")
		}, "x,y"},
		{"a terminating server on the old revision still counts", func(t *testing.T, b *holdBus) {
			b.revision(t, "bus-a", "x", true)
			b.revision(t, "bus-b", "x,y", true)
			b.sts.Status.UpdateRevision = "bus-b"
			b.pod(0, "bus-b")
			b.pod(1, "bus-b")
			b.pod(2, "bus-a", func(p *corev1.Pod) {
				p.DeletionTimestamp = &metav1.Time{Time: time.Now()}
				p.Finalizers = []string{"test/hold"}
			})
		}, "x"},
		{"a revision that is not the StatefulSet's loads nothing", func(t *testing.T, b *holdBus) {
			b.revision(t, "bus-b", "x,y", false)
			b.sts.Status.UpdateRevision = "bus-b"
			b.pod(0, "bus-b")
		}, ""},
		{"a revision rendered before the list was recorded loads nothing", func(t *testing.T, b *holdBus) {
			b.revision(t, "bus-a", "", true)
			b.revision(t, "bus-b", "x,y", true)
			b.sts.Status.UpdateRevision = "bus-b"
			b.pod(0, "bus-a")
		}, ""},
		{"a missing revision loads nothing", func(t *testing.T, b *holdBus) {
			b.revision(t, "bus-b", "x,y", true)
			b.sts.Status.UpdateRevision = "bus-b"
			b.pod(0, "bus-gone")
		}, ""},
		{"a bus pod the StatefulSet doesn't control loads nothing", func(t *testing.T, b *holdBus) {
			b.revision(t, "bus-b", "x,y", true)
			b.sts.Status.UpdateRevision = "bus-b"
			b.pod(0, "bus-other", func(p *corev1.Pod) { p.OwnerReferences = nil })
		}, ""},
		{"no revision records a list, so the Secret alone answers", func(t *testing.T, b *holdBus) {}, "x,y"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b := newHoldBus(agent.DeepCopy())
			tc.setup(t, b)
			b.configSecret(map[string]string{a2aConfigProfilesAnnotation: "x,y"})
			if got := loadedList(loadedOrFatal(t, b.client(), b.agent)); got != tc.want {
				t.Errorf("loaded = %q, want %q", got, tc.want)
			}
		})
	}
}

// With no bus StatefulSet no server runs an older config: the first one
// starts on a config with every bound profile, so nothing waits.
func TestWithNoBusEveryProfileCountsAsLoaded(t *testing.T) {
	for _, replicas := range []int{1, 3} {
		agent := a2aTestAgentWithBusReplicas(replicas)
		agent.Status.BusReplicas = int32(replicas) // #nosec G115 -- 1 or 3
		c := fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent).Build()
		if l := loadedOrFatal(t, c, agent); !l.has("anything") {
			t.Errorf("%d servers, no StatefulSet: loaded = %s, want every profile", replicas, loadedList(l))
		}
		// A StatefulSet deleted without its pods: they still serve.
		orphan := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: a2aNATSName(agent) + "-1", Namespace: agent.Namespace}}
		c = fake.NewClientBuilder().WithScheme(setupScheme()).WithObjects(agent, orphan).Build()
		if l := loadedOrFatal(t, c, agent); l.has("anything") {
			t.Errorf("%d servers, no StatefulSet but a bus pod left: loaded = %s, want nothing", replicas, loadedList(l))
		}
	}
}

// A single server has loaded the list its config Secret renders, narrowed
// to the previous list while a reload is pending or the server may still
// run the earlier config.
func TestASingleServerHasLoadedTheSecretsListOnceTheReloadLands(t *testing.T) {
	agent := a2aSingleServerTestAgent()
	settled := func(b *holdBus) {
		b.sts.Generation = 1
		b.sts.Status.ObservedGeneration = 1
		b.sts.Status.UpdatedReplicas = 1
		b.sts.Status.CurrentRevision, b.sts.Status.UpdateRevision = "bus-a", "bus-a"
		b.plainRevision(t, "bus-a")
	}
	terminating := func(p *corev1.Pod) {
		p.DeletionTimestamp = &metav1.Time{Time: time.Now()}
		p.Finalizers = []string{"test/hold"}
	}
	for _, tc := range []struct {
		name        string
		annotations map[string]string
		setup       func(b *holdBus)
		want        string
	}{
		{"no reload pending, nothing recorded", map[string]string{a2aConfigProfilesAnnotation: "x,y"}, func(b *holdBus) { settled(b); b.pod(0, "bus-a") }, "x,y"},
		{"reload pending", map[string]string{
			a2aConfigProfilesAnnotation: "x,y", a2aBusPreviousProfilesAnnotation: "x",
			a2aBusReloadRequestedAnnotation: "2026-11-11T00:00:00Z", a2aBusReloadBaselineAnnotation: "t0",
		}, func(b *holdBus) { settled(b); b.pod(0, "bus-a") }, "x"},
		{"reload pending, no previous list recorded", map[string]string{
			a2aConfigProfilesAnnotation: "x,y", a2aBusReloadRequestedAnnotation: "2026-11-11T00:00:00Z",
		}, func(b *holdBus) { settled(b); b.pod(0, "bus-a") }, ""},
		{"restarted for a failed reload, the old pod still exiting", map[string]string{
			a2aConfigProfilesAnnotation: "x,y", a2aBusPreviousProfilesAnnotation: "x",
		}, func(b *holdBus) { settled(b); b.pod(0, "bus-a", terminating) }, "x"},
		{"rolling onto a new template", map[string]string{
			a2aConfigProfilesAnnotation: "x,y", a2aBusPreviousProfilesAnnotation: "x",
		}, func(b *holdBus) {
			settled(b)
			b.sts.Generation = 2
			b.pod(0, "bus-a")
		}, "x"},
		{"settled on the new config", map[string]string{
			a2aConfigProfilesAnnotation: "x,y", a2aBusPreviousProfilesAnnotation: "x",
		}, func(b *holdBus) { settled(b); b.pod(0, "bus-a") }, "x,y"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b := newHoldBus(agent.DeepCopy())
			tc.setup(b)
			secret := &corev1.Secret{
				ObjectMeta: metav1.ObjectMeta{Name: a2aNATSConfigSecretName(agent), Namespace: agent.Namespace, Annotations: tc.annotations},
				Data:       map[string][]byte{a2aNATSConfKey: []byte("conf")},
			}
			if got := loadedList(loadedOrFatal(t, b.client(secret), b.agent)); got != tc.want {
				t.Errorf("loaded = %q, want %q", got, tc.want)
			}
		})
	}
}

// The AgentProfile reconciler reads the CR as stored, never resolved. With
// no server count recorded (a served CRD that prunes status.busReplicas, or
// before the first status write) and none asked for, a one-server bus is
// still read by its own pods and revisions, not as the default three: the
// hold's loaded set comes from the servers that exist, so a new profile's
// card doesn't wait on servers that were never rendered.
func TestAnUnrecordedSingleServerIsReadByItsRenderedShape(t *testing.T) {
	rendered := a2aSingleServerTestAgent()
	b := newHoldBus(rendered) // a one-server template
	b.sts.Generation = 1
	b.sts.Status.ObservedGeneration = 1
	b.sts.Status.UpdatedReplicas = 1
	b.sts.Status.CurrentRevision, b.sts.Status.UpdateRevision = "bus-a", "bus-a"
	b.plainRevision(t, "bus-a")
	b.pod(0, "bus-a")
	stored := a2aTestAgent() // no record, no tuning
	stored.Status.BusReplicas = 0
	b.agent = stored
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: a2aNATSConfigSecretName(stored), Namespace: stored.Namespace,
			Annotations: map[string]string{a2aConfigProfilesAnnotation: "x,y"}},
		Data: map[string][]byte{a2aNATSConfKey: []byte("conf")},
	}
	if got := loadedList(loadedOrFatal(t, b.client(secret), stored)); got != "x,y" {
		t.Errorf("loaded = %q, want the single server's Secret list x,y", got)
	}
}

// The config Secret records the server's previous list from the pass that
// changes the config, carries it while the server may still run the earlier
// one, and drops it once the server is settled with no reload pending.
func TestTheConfigSecretRecordsThePreviousListUntilTheServerIsOnTheNewOne(t *testing.T) {
	agent := a2aSingleServerTestAgent()
	b := newHoldBus(agent)
	b.sts.Generation, b.sts.Status.ObservedGeneration, b.sts.Status.UpdatedReplicas = 1, 1, 1
	b.pod(0, "bus-a")
	live := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: a2aNATSConfigSecretName(agent), Namespace: agent.Namespace,
			Annotations: map[string]string{a2aConfigProfilesAnnotation: "x"}},
		Data: map[string][]byte{a2aNATSConfKey: []byte("old")},
	}
	c := b.client(live)
	r := &PlatformAgentReconciler{Client: c, Scheme: setupScheme()}
	ctx := context.Background()

	// A new config: the previous list is what the server has now.
	config := a2aDesiredConfig(agent, "new")
	config.Annotations = map[string]string{a2aConfigProfilesAnnotation: "x,y"}
	if err := r.stampA2ABusPreviousProfiles(ctx, agent, config, b.sts); err != nil {
		t.Fatal(err)
	}
	if got, ok := config.Annotations[a2aBusPreviousProfilesAnnotation]; !ok || got != "x" {
		t.Fatalf("previous = %q (recorded %v), want \"x\"", got, ok)
	}

	// The same config with the reload confirmed and the server settled:
	// the record is dropped.
	live.Data[a2aNATSConfKey] = []byte("new")
	live.Annotations = map[string]string{a2aConfigProfilesAnnotation: "x,y", a2aBusPreviousProfilesAnnotation: "x"}
	if err := c.Update(ctx, live); err != nil {
		t.Fatal(err)
	}
	config = a2aDesiredConfig(agent, "new")
	if err := r.stampA2ABusPreviousProfiles(ctx, agent, config, b.sts); err != nil {
		t.Fatal(err)
	}
	if got, ok := config.Annotations[a2aBusPreviousProfilesAnnotation]; ok {
		t.Fatalf("previous = %q still recorded on a settled server", got)
	}

	// Still pending: carried as it was.
	config = a2aDesiredConfig(agent, "new")
	a2aBusReloadState{requestedAt: "2026-11-11T00:00:00Z", servers: map[string]a2aBusServerRecord{b.sts.Name + a2aNATSPodOrdinalSuffix: {UID: "pod", Start: "s", Loaded: "t0"}}}.stamp(config, b.sts.Name)
	live.Annotations[a2aBusReloadRequestedAnnotation] = "2026-11-11T00:00:00Z"
	if err := c.Update(ctx, live); err != nil {
		t.Fatal(err)
	}
	if err := r.stampA2ABusPreviousProfiles(ctx, agent, config, b.sts); err != nil {
		t.Fatal(err)
	}
	if got := config.Annotations[a2aBusPreviousProfilesAnnotation]; got != "x" {
		t.Fatalf("previous = %q while the reload is pending, want \"x\"", got)
	}
}

// A roll about to start (the StatefulSet this pass applies carries a new
// config hash) keeps the previous list, though the live StatefulSet still
// reads as settled: until the roll replaces the pod, it may run the earlier
// config. So does a retry after the StatefulSet's apply failed, which reads
// the same way.
func TestTheSecretKeepsThePreviousListWhileARollIsComing(t *testing.T) {
	agent := a2aSingleServerTestAgent()
	b := newHoldBus(agent)
	b.sts.Generation, b.sts.Status.ObservedGeneration, b.sts.Status.UpdatedReplicas = 1, 1, 1
	b.pod(0, "bus-a")
	live := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: a2aNATSConfigSecretName(agent), Namespace: agent.Namespace,
			Annotations: map[string]string{a2aConfigProfilesAnnotation: "x,y", a2aBusPreviousProfilesAnnotation: "x"}},
		Data: map[string][]byte{a2aNATSConfKey: []byte("new")},
	}
	r := &PlatformAgentReconciler{Client: b.client(live), Scheme: setupScheme()}
	desired := b.sts.DeepCopy()
	desired.Spec.Template.Annotations = map[string]string{a2aConfigHashAnnotation: "h2"}
	config := a2aDesiredConfig(agent, "new")
	if err := r.stampA2ABusPreviousProfiles(context.Background(), agent, config, desired); err != nil {
		t.Fatal(err)
	}
	if got, ok := config.Annotations[a2aBusPreviousProfilesAnnotation]; !ok || got != "x" {
		t.Fatalf("previous = %q (recorded %v) with a roll coming, want \"x\" kept", got, ok)
	}
	// The same template as the live one: no roll, and a settled server
	// drops the record.
	config = a2aDesiredConfig(agent, "new")
	if err := r.stampA2ABusPreviousProfiles(context.Background(), agent, config, b.sts); err != nil {
		t.Fatal(err)
	}
	if got, ok := config.Annotations[a2aBusPreviousProfilesAnnotation]; ok {
		t.Fatalf("previous = %q still recorded with no roll coming on a settled server", got)
	}
}

// The read side waits for the hash the record names: a StatefulSet that
// reads as settled on an earlier template (its apply failed, or the roll
// hasn't started) still holds the new profile back.
func TestASingleServerOnAnEarlierTemplateHasNotLoadedTheNewList(t *testing.T) {
	agent := a2aSingleServerTestAgent()
	b := newHoldBus(agent)
	b.sts.Generation, b.sts.Status.ObservedGeneration, b.sts.Status.UpdatedReplicas = 1, 1, 1
	b.plainRevision(t, "bus-a")
	b.pod(0, "bus-a")
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: a2aNATSConfigSecretName(agent), Namespace: agent.Namespace, Annotations: map[string]string{
			a2aConfigProfilesAnnotation: "x,y", a2aBusPreviousProfilesAnnotation: "x", a2aBusPreviousUntilHashAnnotation: "h2",
		}},
		Data: map[string][]byte{a2aNATSConfKey: []byte("conf")},
	}
	if got := loadedList(loadedOrFatal(t, b.client(secret), b.agent)); got != "x" {
		t.Errorf("loaded = %q on template h1 with the record waiting for h2, want \"x\"", got)
	}
	b2 := newHoldBus(agent.DeepCopy())
	b2.sts.Spec.Template.Annotations[a2aConfigHashAnnotation] = "h2"
	b2.sts.Generation, b2.sts.Status.ObservedGeneration, b2.sts.Status.UpdatedReplicas = 1, 1, 1
	b2.plainRevision(t, "bus-a")
	b2.pod(0, "bus-a")
	if got := loadedList(loadedOrFatal(t, b2.client(secret.DeepCopy()), b2.agent)); got != "x,y" {
		t.Errorf("loaded = %q settled on h2, want \"x,y\"", got)
	}
}

// The profile list rides the config Secret, which every server reloads.
func TestTheConfigSecretListsTheProfiles(t *testing.T) {
	single := a2aSingleServerTestAgent()
	secret := buildA2ANATSConfigSecret(single, &corev1.Secret{}, &a2aCalloutKeys{}, []string{"y", "x"})
	if got := secret.Annotations[a2aConfigProfilesAnnotation]; got != "x,y" {
		t.Errorf("config Secret lists %q, want \"x,y\"", got)
	}
}

// A newly bound profile waits; one the dispatch config already lists live
// does not, even when the bus can't say it has loaded it.
func TestANewlyBoundProfileIsHeldUntilTheBusHasLoadedIt(t *testing.T) {
	agent := a2aTestAgentWithBusReplicas(3)
	agent.Status.BusReplicas = 3
	b := newHoldBus(agent)
	b.revision(t, "bus-a", "x", true)
	b.revision(t, "bus-b", "x,y,z", true)
	b.sts.Status.UpdateRevision = "bus-b"
	b.pod(0, "bus-a")
	b.configSecret(map[string]string{a2aConfigProfilesAnnotation: "x,y,z"})
	applied, err := json.Marshal(a2aDispatchConfig{Profiles: []a2aDispatchProfile{
		{Name: "z"},
		{Name: "gone", DrainingUntil: time.Now().Add(time.Hour)},
	}})
	if err != nil {
		t.Fatal(err)
	}
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: a2aDispatchConfigName(agent), Namespace: agent.Namespace},
		Data:       map[string]string{a2aDispatchConfigKey: string(applied)},
	}
	r := &PlatformAgentReconciler{Client: b.client(cm), Scheme: setupScheme()}
	profiles := []agentv1alpha1.AgentProfile{
		testAgentProfile(agent.Namespace, "x"),
		testAgentProfile(agent.Namespace, "y"),
		testAgentProfile(agent.Namespace, "z"),
	}
	dispatchable, held, err := r.a2aDispatchableProfiles(context.Background(), agent, profiles)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, p := range dispatchable {
		names = append(names, p.Name)
	}
	if !slices.Equal(names, []string{"x", "z"}) || !slices.Equal(held, []string{"y"}) {
		t.Errorf("dispatchable %v, held %v; want [x z] and [y]", names, held)
	}
}

// A refused profile is neither dispatchable nor held: nothing will ever load
// it, so holding it would requeue every pass for as long as it exists. And
// the split is over the profiles the identity map resolves to: a live
// profile whose ServiceAccount an older one now claims is refused there, so
// it leaves the dispatcher too, rather than staying in it while the callout
// maps its ServiceAccount to the older profile.
func TestTheSplitLeavesRefusedProfilesOut(t *testing.T) {
	agent := a2aTestAgent()
	agent.Status.BusReplicas = 3
	b := newHoldBus(agent)
	b.revision(t, "bus-a", "x,newer", true)
	b.sts.Status.UpdateRevision = "bus-a"
	b.pod(0, "bus-a")
	applied, err := json.Marshal(a2aDispatchConfig{Profiles: []a2aDispatchProfile{{Name: "x"}, {Name: "newer"}}})
	if err != nil {
		t.Fatal(err)
	}
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: a2aDispatchConfigName(agent), Namespace: agent.Namespace},
		Data:       map[string]string{a2aDispatchConfigKey: string(applied)},
	}
	r := &PlatformAgentReconciler{Client: b.client(cm), Scheme: setupScheme()}
	early, late := metav1.NewTime(time.Now().Add(-time.Hour)), metav1.NewTime(time.Now())
	shared := func(p *agentv1alpha1.AgentProfile) { p.Spec.Identity.ServiceAccountName = "shared-sa" }
	profiles := []agentv1alpha1.AgentProfile{
		testAgentProfile(agent.Namespace, "x"),
		testAgentProfile(agent.Namespace, "bad.name"), // refused: not a dot-free label
		testAgentProfile(agent.Namespace, "newer", shared, func(p *agentv1alpha1.AgentProfile) { p.CreationTimestamp = late }),
		testAgentProfile(agent.Namespace, "older", shared, func(p *agentv1alpha1.AgentProfile) { p.CreationTimestamp = early }),
	}
	dispatchable, held, err := r.a2aDispatchableProfiles(context.Background(), agent, profiles)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, p := range dispatchable {
		names = append(names, p.Name)
	}
	if !slices.Equal(names, []string{"x"}) || !slices.Equal(held, []string{"older"}) {
		t.Errorf("dispatchable %v, held %v; want [x] and [older]", names, held)
	}
}

// A profile still draining that is bound again before the bus has loaded it
// is held, and keeps draining until it is dispatchable: its drain and its
// supervisor grant don't end the moment it is re-created.
func TestADrainingProfileBoundAgainKeepsDrainingWhileHeld(t *testing.T) {
	withDispatcher(t)
	withOperatorBusPrincipal(t)
	agent := a2aTestAgent()
	b := newHoldBus(agent)
	b.revision(t, "bus-a", "", true)
	b.sts.Status.UpdateRevision = "bus-a"
	b.pod(0, "bus-a")
	until := metav1.NewTime(time.Now().Add(time.Hour).Truncate(time.Second))
	applied, err := json.Marshal(a2aDispatchConfig{Profiles: []a2aDispatchProfile{{Name: "auditor", Tiers: []string{"read"}, Concurrency: 1, DrainingUntil: until.Time}}})
	if err != nil {
		t.Fatal(err)
	}
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: a2aDispatchConfigName(agent), Namespace: agent.Namespace},
		Data:       map[string]string{a2aDispatchConfigKey: string(applied)},
	}
	p := testAgentProfile(agent.Namespace, "auditor")
	extra := append([]client.Object{b.sts, chartProfileNamespace(agent), &p, cm}, b.objs...)
	r, cl, req := a2aGateTestReconciler(t, agent, extra...)
	ctx := context.Background()
	for i := range 3 {
		if _, err := r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	got := &corev1.ConfigMap{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, got); err != nil {
		t.Fatal(err)
	}
	var cfg a2aDispatchConfig
	if err := json.Unmarshal([]byte(got.Data[a2aDispatchConfigKey]), &cfg); err != nil {
		t.Fatal(err)
	}
	for _, e := range cfg.Profiles {
		if e.Name == "auditor" {
			if e.DrainingUntil.IsZero() {
				t.Errorf("the re-bound held profile is listed live before the bus has it: %+v", e)
			}
			return
		}
	}
	t.Errorf("the re-bound held profile left the dispatch config, ending its drain: %s", got.Data[a2aDispatchConfigKey])
}

// A held profile keeps its own identities in the map, but the dispatcher's
// grant leaves out its supervisor subjects until it is dispatchable.
// The unbucketed shape, where the dispatcher entry carries every profile's
// subjects. With bucketed grants the callout derives each bucket's grants
// from the profile entries and skips the ones the entry lists as held
// (TestABucketedDispatcherEntryListsTheHeldProfiles); the dispatch config
// leaves it out either way.
func TestAHeldProfileIsOutOfTheDispatchersGrantOnly(t *testing.T) {
	withDispatcher(t)
	t.Setenv(a2aDispatcherBucketedGrantsEnvVar, "false") // on unless "false" since #5577
	agent := a2aTestAgent()
	x, y := testAgentProfile(agent.Namespace, "x"), testAgentProfile(agent.Namespace, "y")
	doc, err := renderA2AAuthMapHeld(agent, []agentv1alpha1.AgentProfile{x, y}, []agentv1alpha1.AgentProfile{x}, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	var dispatcher *a2aAuthMapIdentity
	var yIdentities int
	for i := range doc.Identities {
		id := &doc.Identities[i]
		if id.User == a2aDispatcherUser {
			dispatcher = id
		}
		if strings.Contains(id.ServiceAccount, "agentprofile-y-") {
			yIdentities++
		}
	}
	if dispatcher == nil {
		t.Fatal("no dispatcher in the map")
	}
	grants := strings.Join(append(slices.Clone(dispatcher.Grants.Publish), dispatcher.Grants.Subscribe...), " ")
	if !strings.Contains(grants, "a2a.tasks.x.*.supervisor") || strings.Contains(grants, "a2a.tasks.y.") {
		t.Errorf("dispatcher grants %q: want x's supervisor subjects and none of y's", grants)
	}
	if yIdentities == 0 {
		t.Error("the held profile lost its own identities")
	}
}

// With bucketed grants the callout derives a bucket's grants from the
// profile entries, which a held profile keeps, so the dispatcher's entry lists
// it as held for the callout to skip (#5935): listed while held, gone once it
// is dispatchable, and never on an unbucketed entry, which leaves it out by
// construction.
func TestABucketedDispatcherEntryListsTheHeldProfiles(t *testing.T) {
	withDispatcher(t)
	withBucketedGrants(t)
	agent := a2aTestAgent()
	x, y := testAgentProfile(agent.Namespace, "x"), testAgentProfile(agent.Namespace, "y")
	dispatcherOf := func(doc a2aAuthMapDocument) a2aAuthMapIdentity {
		t.Helper()
		for _, id := range doc.Identities {
			if id.User == a2aDispatcherUser {
				return id
			}
		}
		t.Fatal("no dispatcher in the map")
		return a2aAuthMapIdentity{}
	}
	doc, err := renderA2AAuthMapHeld(agent, []agentv1alpha1.AgentProfile{x, y}, []agentv1alpha1.AgentProfile{x}, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := dispatcherOf(doc).Held; !slices.Equal(got, []string{"y"}) {
		t.Errorf("held = %v, want [y] while y is held", got)
	}
	doc, err = renderA2AAuthMapHeld(agent, []agentv1alpha1.AgentProfile{x, y}, []agentv1alpha1.AgentProfile{x, y}, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := dispatcherOf(doc).Held; len(got) != 0 {
		t.Errorf("held = %v once y is dispatchable, want none", got)
	}

	// Sorted, whatever order the profiles were bound in; and a refused
	// profile (no entry, and so never dispatchable) is not held: it would
	// stay listed for good, and a name the operator refuses is one the
	// callout refuses too (#5935 review).
	z, dotted := testAgentProfile(agent.Namespace, "z"), testAgentProfile(agent.Namespace, "dotted.name")
	doc, err = renderA2AAuthMapHeld(agent, []agentv1alpha1.AgentProfile{z, x, y, dotted}, []agentv1alpha1.AgentProfile{x}, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := dispatcherOf(doc).Held; !slices.Equal(got, []string{"y", "z"}) {
		t.Errorf("held = %v, want [y z]: sorted, and without the refused profile", got)
	}

	t.Setenv(a2aDispatcherBucketedGrantsEnvVar, "false")
	doc, err = renderA2AAuthMapHeld(agent, []agentv1alpha1.AgentProfile{x, y}, []agentv1alpha1.AgentProfile{x}, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if got := dispatcherOf(doc).Held; len(got) != 0 {
		t.Errorf("held = %v on an unbucketed entry, want none", got)
	}
}

// The card waits with the dispatcher: a newly bound profile's card is not
// published, and the profile says why, until every bus server has loaded its
// config. A card already on the directory stays.
func TestANewlyBoundProfilesCardWaitsForTheBus(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := a2aTestAgentWithBusReplicas(3)
	agent.Status.BusReplicas = 3
	p := testAgentProfile(agent.Namespace, "auditor")
	b := newHoldBus(agent)
	b.revision(t, "bus-a", "", true)
	b.sts.Status.UpdateRevision = "bus-a"
	b.pod(0, "bus-a")
	b.configSecret(map[string]string{a2aConfigProfilesAnnotation: "auditor"})
	c := b.client(chartProfileNamespace(agent), &p)
	dir := newFakeDirectory()
	h := &profileHarness{t: t, c: c, r: &AgentProfileReconciler{Client: c, Scheme: setupScheme(), Cards: dir}, dir: dir}

	res := h.reconcile(agent.Namespace, "auditor")
	if len(dir.publishes) != 0 {
		t.Fatalf("published %v before the bus loaded the profile", dir.publishes)
	}
	if res.RequeueAfter != a2aBusReloadRecheck {
		t.Errorf("RequeueAfter = %v, want %v while held", res.RequeueAfter, a2aBusReloadRecheck)
	}
	if got := condition(h.profile(agent.Namespace, "auditor"), agentv1alpha1.AgentProfileConditionCardPublished); got.Status != metav1.ConditionFalse || got.Reason != reasonAgentProfileBusConfigPending {
		t.Errorf("CardPublished = %s/%s, want False/%s", got.Status, got.Reason, reasonAgentProfileBusConfigPending)
	}

	// Every server rolls onto a revision listing it: published.
	rev := &appsv1.ControllerRevision{}
	if err := c.Get(context.Background(), types.NamespacedName{Name: "bus-a", Namespace: agent.Namespace}, rev); err != nil {
		t.Fatal(err)
	}
	rev.Data.Raw = []byte(`{"spec":{"template":{"metadata":{"annotations":{"` + a2aConfigProfilesAnnotation + `":"auditor"}}}}}`)
	if err := c.Update(context.Background(), rev); err != nil {
		t.Fatal(err)
	}
	h.reconcile(agent.Namespace, "auditor")
	if !slices.Equal(dir.publishes, []string{"card:auditor"}) {
		t.Fatalf("publishes = %v, want the card once the bus has the profile", dir.publishes)
	}

	// The bus reads as not having it again (a revision that records an
	// empty profile list, so the loaded set comes back empty): the
	// published card stays, read back from the directory.
	rev.Data.Raw = []byte(`{"spec":{"template":{"metadata":{"annotations":{"` + a2aConfigProfilesAnnotation + `":""}}}}}`)
	if err := c.Update(context.Background(), rev); err != nil {
		t.Fatal(err)
	}
	h.reconcile(agent.Namespace, "auditor")
	if got := condition(h.profile(agent.Namespace, "auditor"), agentv1alpha1.AgentProfileConditionCardPublished); got.Reason != reasonAgentProfilePublished {
		t.Errorf("CardPublished reason = %s after the bus read changed, want %s: a published card stays", got.Reason, reasonAgentProfilePublished)
	}
}

// The card waits for the proxies too: with every bus server on a config that
// lists the profile, its card is not published while the identities Secret
// records no proxy pass confirming its identities, and goes out once one does.
func TestANewlyBoundProfilesCardWaitsForTheProxies(t *testing.T) {
	withOperatorBusPrincipal(t)
	agent := a2aTestAgentWithBusReplicas(3)
	agent.Status.BusReplicas = 3
	p := testAgentProfile(agent.Namespace, "auditor")
	b := newHoldBus(agent)
	b.revision(t, "bus-a", "auditor", true)
	b.sts.Status.UpdateRevision = "bus-a"
	b.pod(0, "bus-a")
	b.configSecret(map[string]string{a2aConfigProfilesAnnotation: "auditor"})
	identities := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{
		{ServiceAccount: "system:serviceaccount:profiles:agentprofile-auditor-read", Profile: "auditor", Tier: "read"},
	}}
	secret := identitiesSecretFor(agent, identities, "")
	c := b.client(chartProfileNamespace(agent), &p, secret)
	dir := newFakeDirectory()
	h := &profileHarness{t: t, c: c, r: &AgentProfileReconciler{Client: c, Scheme: setupScheme(), Cards: dir}, dir: dir}

	h.reconcile(agent.Namespace, "auditor")
	if len(dir.publishes) != 0 {
		t.Fatalf("published %v before any proxy pass confirmed the profile's identities", dir.publishes)
	}
	if got := condition(h.profile(agent.Namespace, "auditor"), agentv1alpha1.AgentProfileConditionCardPublished); got.Status != metav1.ConditionFalse || !strings.Contains(got.Message, "ProxyProfileMapLoaded") {
		t.Errorf("CardPublished = %s/%s %q, want False naming ProxyProfileMapLoaded", got.Status, got.Reason, got.Message)
	}

	live := &corev1.Secret{}
	if err := c.Get(context.Background(), client.ObjectKeyFromObject(secret), live); err != nil {
		t.Fatal(err)
	}
	live.Annotations = map[string]string{profileIdentitiesConfirmedAnnotation: encodeProfileIdentityDigests(profileIdentityDigests(identities))}
	if err := c.Update(context.Background(), live); err != nil {
		t.Fatal(err)
	}
	h.reconcile(agent.Namespace, "auditor")
	if !slices.Equal(dir.publishes, []string{"card:auditor"}) {
		t.Fatalf("publishes = %v, want the card once a proxy pass has confirmed the profile", dir.publishes)
	}
}

// The whole pass: with a bus running whose servers haven't loaded a newly
// bound profile, the dispatch config and the dispatcher's grant leave it out,
// the bus config carries it, and the pass asks to look again at the recheck.
func TestTheReconcileHoldsANewProfileOutOfTheDispatcherUntilTheBusHasIt(t *testing.T) {
	withDispatcher(t)
	withOperatorBusPrincipal(t)
	agent := a2aTestAgent()
	b := newHoldBus(agent)
	b.revision(t, "bus-a", "", true)
	b.sts.Status.UpdateRevision = "bus-a"
	b.pod(0, "bus-a")
	p := testAgentProfile(agent.Namespace, "auditor")
	extra := append([]client.Object{b.sts, chartProfileNamespace(agent), &p}, b.objs...)
	r, cl, req := a2aGateTestReconciler(t, agent, extra...)
	ctx := context.Background()

	var res ctrl.Result
	for i := range 3 {
		var err error
		if res, err = r.Reconcile(ctx, req); err != nil {
			t.Fatalf("Reconcile %d: %v", i+1, err)
		}
	}
	if res.RequeueAfter <= 0 || res.RequeueAfter > a2aBusReloadRecheck {
		t.Errorf("RequeueAfter = %v, want at most %v while a profile is held", res.RequeueAfter, a2aBusReloadRecheck)
	}
	cm := &corev1.ConfigMap{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aDispatchConfigName(agent)}, cm); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(cm.Data[a2aDispatchConfigKey], `"auditor"`) {
		t.Errorf("the dispatch config lists the held profile: %s", cm.Data[a2aDispatchConfigKey])
	}
	shard := &corev1.ConfigMap{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aAuthMapShardName(agent, 0)}, shard); err != nil {
		t.Fatal(err)
	}
	// The dispatcher's allows, not the map as a whole: the gateway's entry
	// denies every bound profile's supervisor subjects, held ones included,
	// as nats.conf does (#5301).
	var heldDoc a2aAuthMapDocument
	if err := json.Unmarshal([]byte(shard.Data[a2aAuthMapKey]), &heldDoc); err != nil {
		t.Fatal(err)
	}
	for _, id := range heldDoc.Identities {
		if id.User == a2aDispatcherUser && slices.Contains(id.Grants.Publish, "a2a.tasks.auditor.*.supervisor") {
			t.Error("the dispatcher's grant carries the held profile's supervisor subjects")
		}
	}
	config := &corev1.Secret{}
	if err := cl.Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aNATSConfigSecretName(agent)}, config); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(config.Data[a2aNATSConfKey]), "a2a.tasks.auditor.*.supervisor") {
		t.Error("the bus config lacks the held profile's deny; nothing would ever load it")
	}
}

// A reload a later config was folded into is not confirmed by one load-time
// move: the move may be the earlier write landing, so the wait re-arms off
// the new load time, and the profile it would admit stays held.
func TestAFoldedReloadIsNotConfirmedByTheFirstMove(t *testing.T) {
	r, agent, sts, _ := a2aReloadFixture(t, "v1", map[string]string{
		a2aBusReloadRequestedAnnotation: time.Date(2026, 11, 9, 22, 0, 0, 0, time.UTC).Format(time.RFC3339Nano),
		a2aBusReloadBaselineAnnotation:  "t0",
		a2aBusReloadServersAnnotation:   singleServerRecord("t0"),
	})
	now := time.Date(2026, 11, 9, 22, 0, 30, 0, time.UTC)
	r.busConfigLoadTime = func(context.Context, *agentv1alpha1.PlatformAgent, *corev1.Pod) (string, error) { return "t0", nil }
	config := a2aDesiredConfig(agent, "v2")
	if _, err := r.planA2ABusReload(context.Background(), agent, config, sts.DeepCopy(), now); err != nil {
		t.Fatal(err)
	}
	if config.Annotations[a2aBusReloadFoldedAnnotation] == "" {
		t.Fatalf("a write into a pending reload is not marked folded: %v", config.Annotations)
	}

	// v2 is live with the fold recorded; the load time moves.
	live := &corev1.Secret{}
	if err := r.Get(context.Background(), types.NamespacedName{Name: config.Name, Namespace: config.Namespace}, live); err != nil {
		t.Fatal(err)
	}
	live.Data[a2aNATSConfKey], live.Annotations = []byte("v2"), config.Annotations
	if err := r.Update(context.Background(), live); err != nil {
		t.Fatal(err)
	}
	r.busConfigLoadTime = func(context.Context, *agentv1alpha1.PlatformAgent, *corev1.Pod) (string, error) { return "t1", nil }
	config = a2aDesiredConfig(agent, "v2")
	plan, err := r.planA2ABusReload(context.Background(), agent, config, sts.DeepCopy(), now.Add(time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	if plan.reloaded || plan.restart != "" {
		t.Fatalf("plan = %+v: the first move confirmed a folded reload", plan)
	}
	if state, _ := readA2ABusReloadState(config.Annotations, sts.Name); state.servers[sts.Name+a2aNATSPodOrdinalSuffix].Loaded != "t1" || config.Annotations[a2aBusReloadFoldedAnnotation] != "" {
		t.Errorf("the wait didn't re-arm off the new load time: %v", config.Annotations)
	}
	if config.Annotations[a2aBusReloadRearmedAnnotation] == "" {
		t.Errorf("the re-armed wait isn't marked re-armed: %v", config.Annotations)
	}
}

// A wait re-armed off a folded reload's move is never confirmed by the
// move's absence: at the bound it restarts the only server onto the newest
// write, as any unconfirmed reload does, so no profile is admitted on
// inference. The restart is a Normal Event rather than a failure Warning
// while the server still answers; an unreadable load time is a failure. A
// further move before the bound confirms.
func TestAReArmedFoldedReloadRestartsAtTheBoundWithoutAWarning(t *testing.T) {
	armed := time.Date(2026, 11, 9, 22, 1, 0, 0, time.UTC)
	cases := []struct {
		name        string
		rearmed     bool
		loadTime    string
		loadErr     error
		at          time.Duration
		wantReload  bool
		wantRestart bool
		wantEvent   string
	}{
		{name: "re-armed, quiet to the bound", rearmed: true, loadTime: "t1", at: a2aBusReloadBound, wantRestart: true, wantEvent: corev1.EventTypeNormal + " " + a2aBusConfigReloadFoldedReason},
		{name: "re-armed, before the bound", rearmed: true, loadTime: "t1", at: a2aBusReloadBound - time.Second},
		{name: "re-armed, a further move", rearmed: true, loadTime: "t2", at: time.Minute, wantReload: true, wantEvent: corev1.EventTypeNormal + " " + a2aBusConfigReloadedReason},
		{name: "re-armed, unreadable at the bound", rearmed: true, loadErr: errors.New("refused"), at: a2aBusReloadBound, wantRestart: true, wantEvent: corev1.EventTypeWarning + " " + a2aBusReloadFailedReason},
		{name: "never re-armed, quiet to the bound", loadTime: "t1", at: a2aBusReloadBound, wantRestart: true, wantEvent: corev1.EventTypeWarning + " " + a2aBusReloadFailedReason},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ann := map[string]string{
				a2aBusReloadRequestedAnnotation: armed.Format(time.RFC3339Nano),
				a2aBusReloadBaselineAnnotation:  "t1",
				a2aBusReloadServersAnnotation:   singleServerRecord("t1"),
			}
			if tc.rearmed {
				ann[a2aBusReloadRearmedAnnotation] = "true"
			}
			r, agent, sts, rec := a2aReloadFixture(t, "v2", ann)
			r.busConfigLoadTime = func(context.Context, *agentv1alpha1.PlatformAgent, *corev1.Pod) (string, error) {
				return tc.loadTime, tc.loadErr
			}
			config := a2aDesiredConfig(agent, "v2")
			plan, err := r.planA2ABusReload(context.Background(), agent, config, sts.DeepCopy(), armed.Add(tc.at))
			if err != nil {
				t.Fatal(err)
			}
			if plan.reloaded != tc.wantReload || (plan.restart != "") != tc.wantRestart {
				t.Fatalf("plan = %+v, want reloaded=%v restartPod=%v", plan, tc.wantReload, tc.wantRestart)
			}
			if !tc.wantReload && !tc.wantRestart && config.Annotations[a2aBusReloadRearmedAnnotation] == "" {
				t.Errorf("a still-pending re-armed wait dropped its mark: %v", config.Annotations)
			}
			if err := r.actOnA2ABusReload(context.Background(), agent, plan); err != nil {
				t.Fatal(err)
			}
			if tc.wantRestart && a2aBusPodExists(t, r, sts) {
				t.Error("the bus pod wasn't restarted")
			}
			select {
			case ev := <-rec.Events:
				if tc.wantEvent == "" || !strings.HasPrefix(ev, tc.wantEvent) {
					t.Errorf("event = %q, want %q", ev, tc.wantEvent)
				}
			default:
				if tc.wantEvent != "" {
					t.Errorf("no Event, want %q", tc.wantEvent)
				}
			}
		})
	}
}

// A second config written after the first had already landed, before the
// recheck saw it, is not folded: the bus owes one reload, for the new write,
// and its move confirms it rather than re-arming a wait nothing ends but the
// bound's restart of the only server.
func TestAWriteAfterTheEarlierReloadLandedIsNotFolded(t *testing.T) {
	r, agent, sts, _ := a2aReloadFixture(t, "v1", map[string]string{
		a2aBusReloadRequestedAnnotation: time.Date(2026, 11, 9, 22, 0, 0, 0, time.UTC).Format(time.RFC3339Nano),
		a2aBusReloadBaselineAnnotation:  "t0",
		a2aBusReloadServersAnnotation:   singleServerRecord("t0"),
	})
	now := time.Date(2026, 11, 9, 22, 0, 10, 0, time.UTC)
	r.busConfigLoadTime = func(context.Context, *agentv1alpha1.PlatformAgent, *corev1.Pod) (string, error) { return "t1", nil } // v1 landed
	config := a2aDesiredConfig(agent, "v2")
	if _, err := r.planA2ABusReload(context.Background(), agent, config, sts.DeepCopy(), now); err != nil {
		t.Fatal(err)
	}
	if config.Annotations[a2aBusReloadFoldedAnnotation] != "" {
		t.Fatalf("a write after the earlier reload landed is marked folded: %v", config.Annotations)
	}
	if state, _ := readA2ABusReloadState(config.Annotations, sts.Name); state.servers[sts.Name+a2aNATSPodOrdinalSuffix].Loaded != "t1" {
		t.Fatalf("baseline %q, want the load time v1 left, t1", config.Annotations[a2aBusReloadBaselineAnnotation])
	}

	live := &corev1.Secret{}
	if err := r.Get(context.Background(), types.NamespacedName{Name: config.Name, Namespace: config.Namespace}, live); err != nil {
		t.Fatal(err)
	}
	live.Data[a2aNATSConfKey], live.Annotations = []byte("v2"), config.Annotations
	if err := r.Update(context.Background(), live); err != nil {
		t.Fatal(err)
	}
	r.busConfigLoadTime = func(context.Context, *agentv1alpha1.PlatformAgent, *corev1.Pod) (string, error) { return "t2", nil } // v2 landed
	plan, err := r.planA2ABusReload(context.Background(), agent, a2aDesiredConfig(agent, "v2"), sts.DeepCopy(), now.Add(20*time.Second))
	if err != nil {
		t.Fatal(err)
	}
	if !plan.reloaded {
		t.Errorf("plan = %+v: v2's move did not confirm its reload", plan)
	}
}

// A bus whose render is one server while the StatefulSet still runs three
// (a conversion to one server) is read as the cluster it still is: the
// single server's Secret list from the cluster's time was never confirmed.
func TestABusConvertingToOneServerIsReadAsACluster(t *testing.T) {
	agent := a2aSingleServerTestAgent()
	b := newHoldBus(agent)
	b.sts.Status.Replicas = 3
	b.revision(t, "bus-a", "x", true)
	b.revision(t, "bus-b", "", true)
	b.sts.Status.UpdateRevision = "bus-b"
	b.pod(0, "bus-b")
	b.pod(1, "bus-a")
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: a2aNATSConfigSecretName(agent), Namespace: agent.Namespace,
			Annotations: map[string]string{a2aConfigProfilesAnnotation: "x,y"}},
		Data: map[string][]byte{a2aNATSConfKey: []byte("conf")},
	}
	if got := loadedList(loadedOrFatal(t, b.client(secret), b.agent)); got != "" {
		t.Errorf("loaded = %q mid-conversion, want nothing: the one-server revision records no list", got)
	}
}

// identitiesSecretFor is the profile identity Secret holding c, with record
// as the proxies' confirmed digests ("" for none).
func identitiesSecretFor(agent *agentv1alpha1.PlatformAgent, c credentialProxyProfileConfig, record string) *corev1.Secret {
	s := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: profileIdentitiesSecretName(agent), Namespace: agent.Namespace},
		Data:       map[string][]byte{profileIdentitiesKey: []byte(c.identitiesJSON())},
	}
	if record != "" {
		s.Annotations = map[string]string{profileIdentitiesConfirmedAnnotation: record}
	}
	return s
}

// A profile every bus server has loaded still waits for the proxies: until
// a pass records every replica holding its identities, a worker would be
// refused at one still on the older map. A profile already live stays.
func TestABusLoadedProfileWaitsForTheProxiesToHoldItsIdentities(t *testing.T) {
	agent := a2aTestAgentWithBusReplicas(3)
	agent.Status.BusReplicas = 3
	b := newHoldBus(agent)
	b.revision(t, "bus-a", "x,y,z", true)
	b.sts.Status.UpdateRevision = "bus-a"
	b.pod(0, "bus-a")
	b.configSecret(map[string]string{a2aConfigProfilesAnnotation: "x,y,z"})
	if got := loadedList(loadedOrFatal(t, b.client(), agent)); got != "x,y,z" {
		t.Fatalf("the bus has loaded %q, want x,y,z: the case is about the proxies", got)
	}
	applied, err := json.Marshal(a2aDispatchConfig{Profiles: []a2aDispatchProfile{{Name: "z"}}})
	if err != nil {
		t.Fatal(err)
	}
	cm := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: a2aDispatchConfigName(agent), Namespace: agent.Namespace},
		Data:       map[string]string{a2aDispatchConfigKey: string(applied)},
	}
	confirmed := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{
		{ServiceAccount: "sa-x", Profile: "x", Tier: "read"},
	}}
	current := credentialProxyProfileConfig{Identities: []credentialProxyProfileIdentity{
		{ServiceAccount: "sa-x", Profile: "x", Tier: "read"},
		{ServiceAccount: "sa-y", Profile: "y", Tier: "read"},
		{ServiceAccount: "sa-z", Profile: "z", Tier: "read"},
	}}
	secret := identitiesSecretFor(agent, current, encodeProfileIdentityDigests(profileIdentityDigests(confirmed)))
	r := &PlatformAgentReconciler{Client: b.client(cm, secret), Scheme: setupScheme()}
	profiles := []agentv1alpha1.AgentProfile{
		testAgentProfile(agent.Namespace, "x"),
		testAgentProfile(agent.Namespace, "y"),
		testAgentProfile(agent.Namespace, "z"),
	}
	dispatchable, held, err := r.a2aDispatchableProfiles(context.Background(), agent, profiles)
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	for _, p := range dispatchable {
		names = append(names, p.Name)
	}
	if !slices.Equal(names, []string{"x", "z"}) || !slices.Equal(held, []string{"y"}) {
		t.Errorf("dispatchable %v, held %v; want [x z] and [y]", names, held)
	}
}
