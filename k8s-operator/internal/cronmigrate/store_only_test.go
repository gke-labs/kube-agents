package cronmigrate

import (
	"bytes"
	"context"
	"errors"
	"slices"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	clientgoscheme "k8s.io/client-go/kubernetes/scheme"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// originJob delivered to the conversation it came from, which a schedule
// can't post to yet: it runs store-only, and its record, with the origin
// Hermes recorded, is kept for a later release to carry over (#10780).
var originJob = withField(withField(userJob, "deliver", `"origin"`), "origin", `{"platform":"slack","chat_id":"D0123","thread_id":"1700000000.1"}`)

func storeOnlyRun(t *testing.T, cr *fakeCreator, jobs ...string) (int, Result, string) {
	t.Helper()
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(jobs...)))
	in := inputs(0)
	in.PlatformAgent = "pa"
	var out bytes.Buffer
	code, res := Run(context.Background(), dir, in, "", cr, &out)
	return code, res, out.String()
}

// The record is kept before its schedule is made, and the schedule names
// where, so a schedule never names a record that isn't there.
func TestAStoreOnlyJobsRecordIsKeptBeforeItsScheduleAndNamed(t *testing.T) {
	cr := &fakeCreator{made: map[string]bool{}, objs: map[string]*agentv1alpha1.AgentSchedule{}}
	code, res, out := storeOnlyRun(t, cr, originJob)
	name := scheduleName("ops", "nightly-drift")
	secret := OriginalsSecretName("pa", "ops")
	if code != 0 || !slices.Equal(cr.order, []string{"keep " + name, "create " + name}) {
		t.Fatalf("code %d, order %v:\n%s", code, cr.order, out)
	}
	s := cr.objs[name]
	if string(cr.kept[secret][name]) != originJob || s.Annotations[OriginalAnnotation] != secret+"/"+name ||
		s.Annotations[OriginalSHA256Annotation] != sha256Hex(originJob) || s.Annotations[StoreOnlyAnnotation] != string(ReasonUncarriedDelivery) ||
		s.Spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal || s.Spec.Suspend {
		t.Errorf("kept %q, annotations %v, mode %s, suspend %v", cr.kept[secret][name], s.Annotations, s.Spec.Delivery.Mode, s.Spec.Suspend)
	}
	if !slices.Equal(res.StoreOnly, []string{"ops/nightly-drift"}) || !strings.Contains(out, "runs store-only") || !strings.Contains(out, "1 created store-only") {
		t.Errorf("store-only %v:\n%s", res.StoreOnly, out)
	}
}

// A record that doesn't fit, or whose name already holds another record
// from a run before, is not kept and not named; the job still imports, with
// a note. A failure to keep it fails the job without creating it, so a run
// again does both; the next job goes on.
func TestARecordNotKeptIsNotNamed(t *testing.T) {
	name := scheduleName("ops", "nightly-drift")
	secret := OriginalsSecretName("pa", "ops")
	for _, tc := range []struct {
		what string
		cr   *fakeCreator
		note string
	}{
		{"full", &fakeCreator{full: true}, "didn't fit in Secret " + secret},
		{"differs", &fakeCreator{kept: map[string]map[string][]byte{secret: {name: []byte(`{"id":"nightly-drift"}`)}}}, "a different Hermes record"},
		{"not owned", &fakeCreator{keepErr: ErrOriginalsNotOwned}, "isn't the PlatformAgent's"},
	} {
		tc.cr.made, tc.cr.objs = map[string]bool{}, map[string]*agentv1alpha1.AgentSchedule{}
		code, res, out := storeOnlyRun(t, tc.cr, originJob)
		s := tc.cr.objs[name]
		if code != 0 || res.Created != 1 || s == nil {
			t.Fatalf("%s: code %d:\n%s", tc.what, code, out)
		}
		if _, ok := s.Annotations[OriginalAnnotation]; ok || s.Annotations[OriginalSHA256Annotation] != sha256Hex(originJob) || !strings.Contains(out, tc.note) {
			t.Errorf("%s: annotations %v:\n%s", tc.what, s.Annotations, out)
		}
	}
	cr := &fakeCreator{made: map[string]bool{}, keepErr: errors.New("the API server is unavailable")}
	second := strings.Replace(userJob, `"nightly-drift"`, `"second"`, 1)
	code, res, out := storeOnlyRun(t, cr, originJob, second)
	if code != 1 || res.Failed != 1 || cr.made[name] || !cr.made[scheduleName("ops", "second")] || !strings.Contains(out, "keeping its Hermes record") {
		t.Errorf("code %d, failed %d, made %v:\n%s", code, res.Failed, cr.made, out)
	}
}

// A job the schedule carries exactly keeps no record, so nothing is
// written to a Secret.
func TestACarriedJobKeepsNoRecord(t *testing.T) {
	cr := &fakeCreator{made: map[string]bool{}}
	if code, res, out := storeOnlyRun(t, cr, userJob); code != 0 || len(cr.kept) != 0 || len(res.StoreOnly) != 0 {
		t.Errorf("code %d, kept %v, store-only %v:\n%s", code, cr.kept, res.StoreOnly, out)
	}
}

func secretsClient(t *testing.T, objs ...client.Object) client.Client {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := clientgoscheme.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	return fake.NewClientBuilder().WithScheme(scheme).WithObjects(objs...).Build()
}

// The originals Secret is made owned by the PlatformAgent, gains a key per
// record, keeps a key holding the same bytes, refuses another record under
// a key it has, and takes no record that would pass its budget.
func TestKeepOriginalFillsTheSecretWithinItsBudget(t *testing.T) {
	ctx := context.Background()
	owner := metav1.OwnerReference{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: "pa", UID: "uid-1"}
	c := secretsClient(t)
	cc := clientCreator{c: c, owner: owner}
	read := func() corev1.Secret {
		var sec corev1.Secret
		if err := c.Get(ctx, client.ObjectKey{Namespace: "ns", Name: "originals"}, &sec); err != nil {
			t.Fatal(err)
		}
		return sec
	}
	if kept, err := cc.KeepOriginal(ctx, "ns", "originals", "a", []byte("A")); !kept || err != nil {
		t.Fatalf("first: %v %v", kept, err)
	}
	sec := read()
	if len(sec.OwnerReferences) != 1 || sec.OwnerReferences[0].UID != "uid-1" || sec.Type != corev1.SecretTypeOpaque || string(sec.Data["a"]) != "A" {
		t.Fatalf("secret %+v", sec)
	}
	if kept, err := cc.KeepOriginal(ctx, "ns", "originals", "b", []byte("B")); !kept || err != nil {
		t.Fatalf("second key: %v %v", kept, err)
	}
	if kept, err := cc.KeepOriginal(ctx, "ns", "originals", "a", []byte("A")); !kept || err != nil {
		t.Fatalf("same bytes again: %v %v", kept, err)
	}
	if kept, err := cc.KeepOriginal(ctx, "ns", "originals", "a", []byte("other")); kept || !errors.Is(err, ErrOriginalDiffers) {
		t.Fatalf("other bytes: %v %v", kept, err)
	}
	big := bytes.Repeat([]byte("x"), originalsBudget-1) // with "A" and "B", one byte past
	if kept, err := cc.KeepOriginal(ctx, "ns", "originals", "c", big); kept || err != nil {
		t.Fatalf("past the budget: %v %v", kept, err)
	}
	if sec := read(); len(sec.Data) != 2 || string(sec.Data["a"]) != "A" || string(sec.Data["b"]) != "B" {
		t.Errorf("data changed: %d keys", len(sec.Data))
	}
	if kept, err := cc.KeepOriginal(ctx, "ns", "fresh", "a", bytes.Repeat([]byte("x"), originalsBudget+1)); kept || err != nil {
		t.Fatalf("a record past the budget alone: %v %v", kept, err)
	}
	var none corev1.Secret
	if err := c.Get(ctx, client.ObjectKey{Namespace: "ns", Name: "fresh"}, &none); err == nil {
		t.Error("a Secret was made for a record it can't hold")
	}
}

// A Secret of the originals name that the PlatformAgent doesn't own was made
// by someone else: nothing is added to it, and a key it already has is not
// read as kept.
func TestKeepOriginalLeavesASecretThePlatformAgentDoesntOwn(t *testing.T) {
	ctx := context.Background()
	for _, refs := range [][]metav1.OwnerReference{nil, {{APIVersion: "v1", Kind: "ConfigMap", Name: "x", UID: "uid-other"}}} {
		planted := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Namespace: "ns", Name: "originals", OwnerReferences: refs}, Data: map[string][]byte{"a": []byte("A")}}
		c := secretsClient(t, planted)
		cc := clientCreator{c: c, owner: metav1.OwnerReference{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: "pa", UID: "uid-1"}}
		for _, key := range []string{"a", "b"} {
			if kept, err := cc.KeepOriginal(ctx, "ns", "originals", key, []byte("A")); kept || !errors.Is(err, ErrOriginalsNotOwned) {
				t.Errorf("owners %v, key %s: %v %v", refs, key, kept, err)
			}
		}
		var sec corev1.Secret
		if err := c.Get(ctx, client.ObjectKey{Namespace: "ns", Name: "originals"}, &sec); err != nil || len(sec.Data) != 1 {
			t.Errorf("owners %v: %d keys, %v", refs, len(sec.Data), err)
		}
	}
}

// A job whose failure notices went to a lane of their own keeps its record,
// with a note, whatever its deliver maps to; one whose failure lane is its
// deliver, or unset, keeps none (#10800).
func TestAFailureLaneOfItsOwnKeepsTheRecord(t *testing.T) {
	for _, tc := range []struct {
		deliver, failure string
		kept, storeOnly  bool
	}{
		{`"local"`, `"slack:C1"`, true, false},
		{`"chat"`, `"slack:C1"`, true, false},
		{`"origin"`, `"slack:C1"`, true, true},
		{`"local"`, `["slack:C1","local"]`, true, false},
		{`"slack:C1"`, `"slack:C1"`, true, true}, // kept for its deliver
		{`"local"`, `"local"`, false, false},
		{`"chat"`, `" chat "`, false, false},
		{`"local"`, `""`, false, false},
		{`"local"`, ``, false, false},
		{`"local"`, `5`, true, false}, // unreadable: kept, so nothing is lost unseen
	} {
		raw := withField(withField(userJob, "deliver", tc.deliver), "failure_deliver", tc.failure)
		o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(raw)}}, inputs(0))
		if o.Schedule == nil {
			t.Fatalf("%s / %s: skipped: %s", tc.deliver, tc.failure, o.Skipped)
		}
		kept := o.Original != nil && string(o.Original.Record) == raw && o.Schedule.Annotations[OriginalSHA256Annotation] == sha256Hex(raw)
		noted := strings.Contains(strings.Join(o.Notes, "; "), "its failure notices went to")
		_, so := o.Schedule.Annotations[StoreOnlyAnnotation]
		wantNote := tc.kept && tc.deliver != tc.failure
		if kept != tc.kept || noted != wantNote || so != tc.storeOnly || o.Schedule.Spec.Suspend {
			t.Errorf("deliver %s, failure %s: kept %v, noted %v, store-only %v, suspended %v; want kept %v, noted %v, store-only %v",
				tc.deliver, tc.failure, kept, noted, so, o.Schedule.Spec.Suspend, tc.kept, wantNote, tc.storeOnly)
		}
	}
}

// The failure lane is compared as the lane it reaches, as deliveryMode reads
// deliver: no target is local, local beside another target adds nothing, and
// order doesn't matter. Only a lane the reports didn't reach is noted.
func TestAFailureLaneThatReachesTheReportsLaneIsNotNoted(t *testing.T) {
	for _, tc := range []struct {
		deliver, failure string
		noted            bool
	}{
		{``, `"local"`, false},
		{`""`, `"local"`, false},
		{`"chat,local"`, `"local,chat"`, false},
		{`"chat"`, `"chat,local"`, false},
		{`"chat"`, `["local","chat","chat"]`, false},
		{`"local"`, `"slack:C1"`, true},
		{``, `"chat"`, true},
	} {
		raw := withField(withField(userJob, "deliver", tc.deliver), "failure_deliver", tc.failure)
		o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(raw)}}, inputs(0))
		if o.Schedule == nil {
			t.Fatalf("%s / %s: skipped: %s", tc.deliver, tc.failure, o.Skipped)
		}
		noted := strings.Contains(strings.Join(o.Notes, "; "), "its failure notices went to")
		if noted != tc.noted || (o.Original != nil) != tc.noted {
			t.Errorf("deliver %s, failure %s: noted %v, record kept %v; want %v", tc.deliver, tc.failure, noted, o.Original != nil, tc.noted)
		}
	}
}

// failure_deliver is the agent's to write and not otherwise bounded: the
// note quotes it clipped, so a long value can't flood the log.
func TestALongFailureLaneIsClippedInTheNote(t *testing.T) {
	long := `"slack:` + strings.Repeat("C", 4000) + `"`
	raw := withField(withField(userJob, "deliver", `"local"`), "failure_deliver", long)
	o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(raw)}}, inputs(0))
	for _, n := range o.Notes {
		if strings.Contains(n, "its failure notices went to") && len(n) > 400 {
			t.Fatalf("the note is %d bytes; want the value clipped", len(n))
		}
	}
}

// The originals Secret's name is one of the operator's Secret name forms, so
// no external MCP server's credentialsRef may name it: its keys hold job
// prompts and chat or DM ids.
func TestTheOriginalsSecretIsAnOperatorSecretName(t *testing.T) {
	name := OriginalsSecretName("pa", "ops")
	if !agentv1alpha1.IsOperatorSecretName(name) || !agentv1alpha1.IsExternalMCPReservedSecretName(name) {
		t.Fatalf("%s isn't an operator Secret name form", name)
	}
}

// The originals Secret's owner is the PlatformAgent the operator passes in,
// the object it is reconciling: nothing else supplies a uid (#9880 PR 2).
func TestTheSecretsOwnerIsTheCallersPlatformAgent(t *testing.T) {
	ctx := context.Background()
	c := secretsClient(t)
	live := metav1.OwnerReference{APIVersion: agentv1alpha1.GroupVersion.String(), Kind: "PlatformAgent", Name: "pa", UID: "uid-live"}
	if kept, err := NewClientCreator(c, live).KeepOriginal(ctx, "ns", "originals", "a", []byte("A")); !kept || err != nil {
		t.Fatalf("keep: %v %v", kept, err)
	}
	var sec corev1.Secret
	if err := c.Get(ctx, client.ObjectKey{Namespace: "ns", Name: "originals"}, &sec); err != nil {
		t.Fatal(err)
	}
	if len(sec.OwnerReferences) != 1 || sec.OwnerReferences[0] != live {
		t.Errorf("owners %+v, want exactly %+v", sec.OwnerReferences, live)
	}
}
