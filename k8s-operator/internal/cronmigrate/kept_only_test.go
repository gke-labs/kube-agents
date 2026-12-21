package cronmigrate

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strings"
	"testing"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
)

// assertKeptOnly holds o to a kept-only record (#10783): a migrated user
// schedule, suspended and store-only under code, its placeholder schedule
// and prompt, its original record kept whole with its sha256, and a note
// saying why and that it is kept, not run.
func assertKeptOnly(t *testing.T, o Outcome, code StoreOnlyReason, why string) {
	t.Helper()
	if o.Skipped != "" || o.Schedule == nil {
		t.Fatalf("outcome = %+v, want a kept-only record for %q", o, why)
	}
	s := o.Schedule
	if !s.Spec.Suspend || s.Spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal {
		t.Errorf("suspend=%v delivery=%q, want suspended and store-only", s.Spec.Suspend, s.Spec.Delivery.Mode)
	}
	if s.Annotations[StoreOnlyAnnotation] != string(code) {
		t.Errorf("%s = %q, want %q", StoreOnlyAnnotation, s.Annotations[StoreOnlyAnnotation], code)
	}
	if s.Labels[MigratedFromLabel] != MigratedFromHermesCron || s.Annotations[JobIDAnnotation] == "" {
		t.Errorf("labels %v annotations %v, want the migration's marks", s.Labels, s.Annotations)
	}
	if s.Spec.Schedule != keptOnlySchedule || !strings.Contains(s.Spec.Prompt, "kept from Hermes cron and is not run") || !strings.Contains(s.Spec.Prompt, s.Name) {
		t.Errorf("schedule %q prompt %q, want the placeholders naming its record", s.Spec.Schedule, s.Spec.Prompt)
	}
	if s.Spec.Script != "" || len(s.Spec.Skills) > 0 || s.Spec.MaxTurns != nil {
		t.Errorf("spec %+v, want only the placeholders", s.Spec)
	}
	if o.Original == nil || o.Original.Key != s.Name || len(o.Original.Record) == 0 {
		t.Fatalf("original = %+v, want the record under the schedule's name", o.Original)
	}
	sum := sha256.Sum256(o.Original.Record)
	if s.Annotations[OriginalSHA256Annotation] != hex.EncodeToString(sum[:]) {
		t.Errorf("sha256 annotation doesn't match the kept record")
	}
	if len(o.Notes) == 0 || !strings.Contains(o.Notes[0], why) || !strings.Contains(o.Notes[0], "kept, not run") {
		t.Errorf("notes = %q, want why (%q) and that it is kept, not run", o.Notes, why)
	}
}

// Every kept code but the uncarried delivery is one the controller holds
// forever (default deny there); the import's own codes must never be the
// one that runs.
func TestEveryKeptOnlyCodeIsHeldByTheController(t *testing.T) {
	for _, code := range []StoreOnlyReason{ReasonInvalid, ReasonScript, ReasonNotCron} {
		if code == ReasonUncarriedDelivery || controller.MigratedStoreOnlyRuns(string(code)) {
			t.Errorf("%q: not held by the controller", code)
		}
	}
	if string(ReasonUncarriedDelivery) != controller.MigratedStoreOnlyUncarriedDelivery {
		t.Errorf("the runnable code differs between the import and the controller")
	}
}

// The placeholders never trip the import's own checks or the controller's
// floor: a yearly expression that fires.
func TestTheKeptOnlyPlaceholderScheduleIsOneTheOperatorReads(t *testing.T) {
	interval, err := controller.UserScheduleInterval(keptOnlySchedule)
	if err != nil || interval < controller.UserScheduleMinInterval {
		t.Fatalf("placeholder %q: interval %s, err %v", keptOnlySchedule, interval, err)
	}
}

// A job with no usable id is named from its bytes, not its place in the
// file: moved, it names the same record; changed, another. A second job
// with an id already taken is named apart from the first.
func TestAJobWithNoUsableIDIsNamedFromItsBytes(t *testing.T) {
	noID := withField(userJob, "id", "")
	first := Plan([]File{{Profile: "ops", Data: jobsFileOf(noID, userJob)}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	moved := Plan([]File{{Profile: "ops", Data: jobsFileOf(userJob, noID)}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	name := func(os []Outcome, id string) string {
		for _, o := range os {
			if o.Schedule != nil && o.Schedule.Annotations[StoreOnlyAnnotation] == string(ReasonInvalid) {
				return o.Schedule.Name
			}
		}
		t.Fatalf("no kept record in %+v", os)
		return ""
	}
	if name(first, "") != name(moved, "") {
		t.Errorf("a job with no id moved in its file was named %q, then %q", name(first, ""), name(moved, ""))
	}
	changed := Plan([]File{{Profile: "ops", Data: jobsFileOf(withField(noID, "prompt", `"other"`))}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	if name(changed, "") == name(first, "") {
		t.Errorf("two different jobs with no id share the name %q", name(first, ""))
	}
	twice := Plan([]File{{Profile: "ops", Data: jobsFileOf(userJob, withField(userJob, "prompt", `"second"`))}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	if len(twice) != 2 || twice[0].Schedule == nil || twice[1].Schedule == nil || twice[0].Schedule.Name == twice[1].Schedule.Name {
		t.Fatalf("outcomes = %+v, want the first imported and the second kept under its own name", twice)
	}
	assertKeptOnly(t, twice[1], ReasonInvalid, "a second job with this id")
}

// A run again plans the same records: same names, same bytes.
func TestKeptOnlyRecordsAreTheSameOnARunAgain(t *testing.T) {
	data := jobsFileOf(withField(userJob, "script", `"report.py"`), `"just a string"`, withField(withField(userJob, "id", `"j2"`), "schedule", `{"kind":"interval","minutes":30}`))
	a := Plan([]File{{Profile: "ops", Data: data}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	b := Plan([]File{{Profile: "ops", Data: data}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	ja, _ := json.Marshal(a)
	jb, _ := json.Marshal(b)
	if string(ja) != string(jb) {
		t.Fatalf("two plans of one file differ")
	}
}

// A kept-only record never runs, so it takes no place under the cap: with
// the install full, it is still made, and a job that would run is skipped.
func TestAKeptOnlyRecordIsMadeWithTheCapFull(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(withField(userJob, "script", `"report.py"`), withField(userJob, "id", `"runs"`))))
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	code, res := Run(context.Background(), dir, inputs(controller.MaxUserSchedules), "", cr, &out)
	if code != 0 || res.Created != 1 || res.Skipped != 1 || !cr.made[scheduleName("ops", "nightly-drift")] || cr.made[scheduleName("ops", "runs")] {
		t.Fatalf("code %d, %+v, made %v, want the kept record made and the running job capped:\n%s", code, res, cr.made, out.String())
	}
	if !strings.Contains(out.String(), "kept, never run") || !strings.Contains(out.String(), CapReason) {
		t.Errorf("log doesn't say which was kept and which capped:\n%s", out.String())
	}
}
