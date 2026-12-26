package controller

import (
	"context"
	"encoding/json"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// Against a real API server: an empty stallWatch section (a default install's
// render) survives the CRD's structural schema as {}, never pruned to absent,
// and a set one round-trips. And an operator from before the field, which
// writes the whole spec back without it (updateBuiltinSchedule), drops it: a
// rollback past the field leaves the row without settings once that operator
// next writes it, and the script then fails visibly on the missing section.
func TestASettingsSectionSurvivesTheAPIServerAndAnOlderWriteDropsItEnvtest(t *testing.T) {
	cl, _ := startEnvtest(t)
	ctx := context.Background()
	ns := "settings-envtest"
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: ns}}); err != nil {
		t.Fatal(err)
	}
	sched := func(name string, sw *agentv1alpha1.StallWatchSpec) *agentv1alpha1.AgentSchedule {
		return &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns,
				Labels: map[string]string{agentv1alpha1.AgentScheduleOriginLabel: agentv1alpha1.AgentScheduleOriginBuiltin}},
			Spec: agentv1alpha1.AgentScheduleSpec{Schedule: "0 * * * *", Script: "stall-watch",
				ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: helpersProfileName},
				Settings:   &agentv1alpha1.AgentScheduleSettings{StallWatch: sw}},
		}
	}
	settingsJSON := func(name string) string {
		u := &unstructured.Unstructured{}
		u.SetAPIVersion(agentv1alpha1.GroupVersion.String())
		u.SetKind("AgentSchedule")
		if err := cl.Get(ctx, client.ObjectKey{Namespace: ns, Name: name}, u); err != nil {
			t.Fatal(err)
		}
		v, found, _ := unstructured.NestedFieldNoCopy(u.Object, "spec", "settings")
		if !found {
			return "absent"
		}
		raw, _ := json.Marshal(v)
		return string(raw)
	}

	if err := cl.Create(ctx, sched("empty", &agentv1alpha1.StallWatchSpec{})); err != nil {
		t.Fatal(err)
	}
	if got := settingsJSON("empty"); got != `{"stallWatch":{}}` {
		t.Fatalf("an empty section reads back as %s, want {\"stallWatch\":{}}", got)
	}
	min := int32(30)
	if err := cl.Create(ctx, sched("set", &agentv1alpha1.StallWatchSpec{ExcludeNamespaces: []string{"payments"}, MinStallAgeMinutes: &min})); err != nil {
		t.Fatal(err)
	}
	if got := settingsJSON("set"); got != `{"stallWatch":{"excludeNamespaces":["payments"],"minStallAgeMinutes":30}}` {
		t.Fatalf("a set section reads back as %s", got)
	}

	// An older operator's write: the whole spec, as a type without the field
	// encodes it.
	u := &unstructured.Unstructured{}
	u.SetAPIVersion(agentv1alpha1.GroupVersion.String())
	u.SetKind("AgentSchedule")
	if err := cl.Get(ctx, client.ObjectKey{Namespace: ns, Name: "set"}, u); err != nil {
		t.Fatal(err)
	}
	unstructured.RemoveNestedField(u.Object, "spec", "settings")
	if err := cl.Update(ctx, u); err != nil {
		t.Fatal(err)
	}
	if got := settingsJSON("set"); got != "absent" {
		t.Fatalf("an older operator's write left settings %s", got)
	}
}
