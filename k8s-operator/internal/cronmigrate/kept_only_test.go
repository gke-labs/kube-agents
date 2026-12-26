package cronmigrate

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"strings"
	"testing"

	"k8s.io/apimachinery/pkg/types"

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
	if s.Spec.Schedule != keptOnlySchedule || !strings.Contains(s.Spec.Prompt, "kept from Hermes cron and is not run") || !strings.Contains(s.Spec.Prompt, OriginalAnnotation) || !strings.Contains(s.Spec.Prompt, s.Name) {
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
	for _, code := range []StoreOnlyReason{ReasonInvalid, ReasonScript, ReasonNotCron, ReasonUnlistedProfile, ReasonOutOfBounds, ReasonEditedBuiltin, ReasonOverCap, ReasonRefused} {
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
// the install full, it is still made, and a job that would run is kept
// too, past the cap, rather than lost.
func TestAKeptOnlyRecordIsMadeWithTheCapFull(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(withField(userJob, "script", `"report.py"`), withField(userJob, "id", `"runs"`))))
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	code, res := Run(context.Background(), dir, inputs(controller.MaxUserSchedules), "", cr, &out)
	if code != 0 || res.Created != 2 || res.Skipped != 0 || len(res.StoreOnly) != 2 {
		t.Fatalf("code %d, %+v, made %v, want both kept: the script job, and the running one past the cap:\n%s", code, res, cr.made, out.String())
	}
	if !strings.Contains(out.String(), "kept, never run") || !strings.Contains(out.String(), CapReason) {
		t.Errorf("log doesn't say which was kept and which capped:\n%s", out.String())
	}
}

// A job on a profile the operator doesn't list keeps its original profile
// name (I-1047 A): suspended, store-only, never run, its profile named.
func TestAnUnlistedProfileJobKeepsItsProfileName(t *testing.T) {
	o := onlyOutcome(t, []File{{Profile: "gone", Data: jobsFileOf(userJob)}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	assertKeptOnly(t, o, ReasonUnlistedProfile, `its profile "gone" is not an AgentProfile`)
	if o.Schedule.Spec.ProfileRef.Name != "gone" {
		t.Errorf("profileRef = %q, want the original name", o.Schedule.Spec.ProfileRef.Name)
	}
}

// Only a name profileRef can't hold (over 63 characters; a profile is a
// directory name, never empty) gets a stand-in, with the original named in
// the record's prompt and the note.
func TestAProfileNameTooLongForAProfileRefGetsAStandIn(t *testing.T) {
	long := strings.Repeat("p", 64)
	o := onlyOutcome(t, []File{{Profile: long, Data: jobsFileOf(userJob)}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	assertKeptOnly(t, o, ReasonUnlistedProfile, "is not an AgentProfile")
	ref := o.Schedule.Spec.ProfileRef.Name
	if ref == long || len(ref) > 63 || !strings.HasPrefix(ref, "hermes-profile-") {
		t.Errorf("profileRef = %q, want a stand-in", ref)
	}
	if !strings.Contains(o.Schedule.Spec.Prompt, long) || !strings.Contains(strings.Join(o.Notes, " "), long) {
		t.Errorf("the original profile isn't named in the prompt and note: %q / %q", o.Schedule.Spec.Prompt, o.Notes)
	}
	for _, p := range []string{"ops", strings.Repeat("p", 63), "Odd_Name.1"} {
		if keptProfileRef(p) != p {
			t.Errorf("%q got a stand-in; profileRef holds it", p)
		}
	}
}

// The jobs the import drops rather than keeps: an unedited copy of a
// built-in (its row covers it) and a one-shot that already ran.
func TestTheDroppedJobsAreNotKept(t *testing.T) {
	for name, job := range map[string]string{
		"a one-shot that ran": withField(userJob, "state", `"completed"`),
		"a retired built-in":  withField(userJob, "id", `"blueprint-sync"`),
	} {
		o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(job)}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
		if o.Schedule != nil || o.Skipped == "" {
			t.Errorf("%s: %+v, want dropped", name, o)
		}
	}
}

// Kept-only records have a bound of their own (MaxKeptRecords): a jobs.json
// of many small unrunnable entries makes at most that many objects, and the
// rest are kept together in one record (OverBoundKey), with a notice
// naming the count: none is lost. A run again keeps the same.
func TestKeptOnlyRecordsHaveABoundOfTheirOwn(t *testing.T) {
	var jobs []string
	for i := 0; i < 200; i++ {
		jobs = append(jobs, fmt.Sprintf(`"not a job %d"`, i))
	}
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(jobs...)))
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	if res.Created != MaxKeptRecords || res.Skipped != 0 || res.OverBound != 200-MaxKeptRecords {
		t.Fatalf("%+v, want %d kept and %d together", res, MaxKeptRecords, 200-MaxKeptRecords)
	}
	got := overBoundOf(t, cr, "ops")
	if len(got.Jobs) != 200-MaxKeptRecords || string(got.Jobs[0].Job) != fmt.Sprintf(`"not a job %d"`, MaxKeptRecords) {
		t.Fatalf("the record past the bound holds %d jobs, want %d starting with job %d", len(got.Jobs), 200-MaxKeptRecords, MaxKeptRecords)
	}
	if !strings.Contains(out.String(), fmt.Sprintf("NOTICE: %d jobs past the bound", 200-MaxKeptRecords)) {
		t.Errorf("no notice naming the count:\n%s", out.String()[max(0, len(out.String())-1500):])
	}
	var again bytes.Buffer
	_, res = Run(context.Background(), dir, inputs(0), "", cr, &again)
	if res.Created != 0 || res.Existed != MaxKeptRecords || res.OverBound != 200-MaxKeptRecords || res.Failed != 0 {
		t.Fatalf("a run again: %+v, want the kept ones there and the rest kept together again", res)
	}
}

// overBoundOf reads the record of jobs past the bound, kept in profile's
// originals Secret.
func overBoundOf(t *testing.T, cr *fakeCreator, profile string) struct {
	Jobs []struct {
		Profile string
		Job     json.RawMessage
	}
	Files []struct {
		Profile string
		Bytes   []byte
	}
} {
	t.Helper()
	var r struct {
		Jobs []struct {
			Profile string
			Job     json.RawMessage
		}
		Files []struct {
			Profile string
			Bytes   []byte
		}
	}
	data, ok := overBoundData(cr, profile)
	if !ok {
		t.Fatalf("no record past the bound in %s's Secret", profile)
	}
	if err := json.Unmarshal(data, &r); err != nil {
		t.Fatalf("the record past the bound: %v", err)
	}
	return r
}

// The API server refusing a job's schedule keeps the job as a record,
// never run, when the record itself is admitted.
func TestARefusedScheduleIsKept(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob)))
	cr := &fakeCreator{made: map[string]bool{}, invalidRunning: true}
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	if res.Created != 1 || len(res.StoreOnly) != 1 || !strings.Contains(out.String(), "the API server refused the schedule it would make") {
		t.Fatalf("%+v, want the job kept after the refusal:\n%s", res, out.String())
	}
}

// A jobs.json read but not a jobs file is kept as a free-standing record:
// its first bytes, under FileOriginalKey, with no schedule, and the log says
// so. A file that couldn't be read keeps nothing and says that.
func TestAnUnreadableJobsFileIsKeptWithNoSchedule(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", `{"jobs": [`)
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	code, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	secret := OriginalsSecretName(inputs(0).PlatformAgent, "ops")
	if code != 0 || res.Skipped != 1 || res.Created != 0 || string(cr.kept[secret][FileOriginalKey]) != `{"jobs": [` {
		t.Fatalf("code %d, %+v, kept %v, want the file's bytes kept with no schedule:\n%s", code, res, cr.kept, out.String())
	}
	if !strings.Contains(out.String(), FileOriginalKey) || !strings.Contains(out.String(), "sha256") {
		t.Errorf("the log doesn't say where it is kept:\n%s", out.String())
	}
	big := `"` + strings.Repeat("x", OriginalMaxBytes+10) + `"`
	o := Plan([]File{{Profile: "ops", Data: []byte(`{"jobs": ` + big)}}, inputs(0))
	if len(o) != 1 || o[0].Original == nil || len(o[0].Original.Record) != OriginalMaxBytes {
		t.Fatalf("a big unreadable file: %+v, want its first %d bytes", o, OriginalMaxBytes)
	}
	none := Plan([]File{{Profile: "ops", Err: errors.New("jobs.json is not a regular file")}}, inputs(0))
	if len(none) != 1 || none[0].Original != nil || none[0].Skipped == "" {
		t.Fatalf("a file not read: %+v, want a skip and nothing kept", none)
	}
}

// The one refusal: the profiles directory itself can't be read. The run
// fails and names the fix; nothing is planned or made.
func TestAnUnreadableProfilesDirFailsAndNamesTheFix(t *testing.T) {
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	code, res := Run(context.Background(), filepath.Join(t.TempDir(), "missing"), inputs(0), "", cr, &out)
	if code != 1 || res.Created != 0 || len(cr.made) != 0 || !strings.Contains(out.String(), ProfilesDirFix) {
		t.Fatalf("code %d, %+v, want a failure naming the fix:\n%s", code, res, out.String())
	}
}

// A name held by another object (not this job's own record from a run
// before) keeps the job, never run, under a name of its own; a run again
// finds the same. This job's own record found again is left as it is.
func TestAJobWhoseNameIsTakenIsKeptUnderItsOwn(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob)))
	name := scheduleName("ops", "nightly-drift")
	foreign := &agentv1alpha1.AgentSchedule{}
	foreign.Name, foreign.UID = name, "uid-1"
	foreign.Spec.ProfileRef.Name = "ops"
	cr := &fakeCreator{made: map[string]bool{}, foreign: map[string]*agentv1alpha1.AgentSchedule{name: foreign}}
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	if res.Created != 1 || res.Existed != 0 || len(res.StoreOnly) != 1 || !strings.Contains(out.String(), "is held by another schedule") {
		t.Fatalf("%+v, want the job kept under its own name:\n%s", res, out.String())
	}
	var kept *agentv1alpha1.AgentSchedule
	for n, s := range cr.all {
		if n != name {
			kept = s
		}
	}
	if kept == nil || kept.Annotations[StoreOnlyAnnotation] != string(ReasonNameTaken) || !kept.Spec.Suspend {
		t.Fatalf("kept = %+v, want a name-taken record", kept)
	}
	var again bytes.Buffer
	_, res = Run(context.Background(), dir, inputs(0), "", cr, &again)
	if res.Created != 0 || res.Existed != 1 {
		t.Fatalf("a run again: %+v, want the kept record found", res)
	}

	own := t.TempDir()
	writeProfile(t, own, "ops", string(jobsFileOf(userJob)))
	cr2 := &fakeCreator{made: map[string]bool{}}
	Run(context.Background(), own, inputs(0), "", cr2, &bytes.Buffer{})
	var third bytes.Buffer
	_, res = Run(context.Background(), own, inputs(0), "", cr2, &third)
	if res.Existed != 1 || res.Created != 0 || len(cr2.all) != 1 {
		t.Fatalf("its own record found again: %+v, %d objects, want it left as it is", res, len(cr2.all))
	}
}

// Free-standing records count against the kept bound too: many profiles
// with a broken jobs.json keep at most MaxKeptRecords records of their own,
// and the rest's bytes go in the one record past the bound.
func TestUnreadableJobsFilesCountAgainstTheKeptBound(t *testing.T) {
	dir := t.TempDir()
	for i := 0; i < MaxKeptRecords+3; i++ {
		writeProfile(t, dir, fmt.Sprintf("p%03d", i), `{"jobs": [`)
	}
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	Run(context.Background(), dir, inputs(0), "", cr, &out)
	if len(cr.kept) != MaxKeptRecords+1 {
		t.Fatalf("%d Secrets written, want %d and one holding the rest", len(cr.kept), MaxKeptRecords+1)
	}
	got := overBoundOf(t, cr, fmt.Sprintf("p%03d", MaxKeptRecords))
	if len(got.Files) != 3 || string(got.Files[0].Bytes) != `{"jobs": [` {
		t.Fatalf("the record past the bound holds %d files, want 3", len(got.Files))
	}
}

// A holder of the job's name from the same profile but another job is not
// this job's record: the job is kept under its own name.
func TestAHolderFromTheSameProfileWithAnotherJobIsNotTheJobsOwn(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob)))
	name := scheduleName("ops", "nightly-drift")
	other := &agentv1alpha1.AgentSchedule{}
	other.Name, other.UID = name, "uid-2"
	other.Labels = map[string]string{MigratedFromLabel: MigratedFromHermesCron}
	other.Annotations = map[string]string{JobIDAnnotation: "another-job"}
	other.Spec.ProfileRef.Name = "ops"
	cr := &fakeCreator{made: map[string]bool{}, foreign: map[string]*agentv1alpha1.AgentSchedule{name: other}}
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	if res.Created != 1 || res.Existed != 0 || len(res.StoreOnly) != 1 {
		t.Fatalf("%+v, want the job kept under its own name:\n%s", res, out.String())
	}
}

// With the kept bound spent, a job whose name is taken goes in the record
// past the bound, not logged as already there.
func TestATakenNameWithTheKeptBoundSpentIsKeptPastTheBound(t *testing.T) {
	var jobs []string
	for i := 0; i < MaxKeptRecords; i++ {
		jobs = append(jobs, fmt.Sprintf(`"not a job %d"`, i))
	}
	jobs = append(jobs, userJob)
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(jobs...)))
	name := scheduleName("ops", "nightly-drift")
	foreign := &agentv1alpha1.AgentSchedule{}
	foreign.Name, foreign.UID = name, "uid-3"
	cr := &fakeCreator{made: map[string]bool{}, foreign: map[string]*agentv1alpha1.AgentSchedule{name: foreign}}
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	if res.Existed != 0 || res.Skipped != 0 || res.OverBound != 1 || len(overBoundOf(t, cr, "ops").Jobs) != 1 {
		t.Fatalf("%+v, want the taken job kept past the bound", res)
	}
}

// An over-cap record holds the job's own name; a later run with room finds
// it, says it is kept, and leaves it so: a person re-creates it to run it.
func TestAnOverCapRecordFoundLaterIsLeftKept(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob)))
	cr := &fakeCreator{made: map[string]bool{}}
	Run(context.Background(), dir, inputs(controller.MaxUserSchedules), "", cr, &bytes.Buffer{})
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	if res.Existed != 1 || res.Created != 0 || !strings.Contains(out.String(), "kept, never run, as over-cap") {
		t.Fatalf("%+v, want the kept record found and named:\n%s", res, out.String())
	}
}

// A job carrying an uncarried delivery keeps its record under its
// schedule's name; with that name another object's, nothing is kept under
// it, and the job is kept under a name of its own.
func TestNoRecordIsKeptUnderANameAnotherObjectHolds(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(withField(userJob, "deliver", `"telegram:123"`))))
	name := scheduleName("ops", "nightly-drift")
	foreign := &agentv1alpha1.AgentSchedule{}
	foreign.Name, foreign.UID = name, "uid-4"
	cr := &fakeCreator{made: map[string]bool{}, foreign: map[string]*agentv1alpha1.AgentSchedule{name: foreign}}
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	for _, records := range cr.kept {
		if _, ok := records[name]; ok {
			t.Fatalf("a record was kept under %s, another object's name", name)
		}
	}
	if res.Created != 1 || len(res.StoreOnly) != 1 {
		t.Fatalf("%+v, want the job kept under its own name:\n%s", res, out.String())
	}
}

// A record past the bound over OriginalMaxBytes keeps its first bytes, and
// the notice gives the whole record's length and sha256.
func TestABigRecordPastTheBoundIsTruncatedWithItsHash(t *testing.T) {
	var jobs []string
	for i := 0; i < MaxKeptRecords; i++ {
		jobs = append(jobs, fmt.Sprintf(`"not a job %d"`, i))
	}
	for i := 0; i < 10; i++ {
		jobs = append(jobs, fmt.Sprintf(`"%d%s"`, i, strings.Repeat("x", 10<<10)))
	}
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(jobs...)))
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	data, _ := overBoundData(cr, "ops")
	var parsed struct{ Jobs []json.RawMessage }
	if res.OverBound != 10 || len(data) > OriginalMaxBytes || json.Unmarshal(data, &parsed) != nil || len(parsed.Jobs) != 6 {
		t.Fatalf("%+v, kept %d bytes, want valid JSON of the 6 whole jobs that fit", res, len(data))
	}
	// Each job is about 10 KiB, so 6 fit whole in 64 KiB: the notice says so.
	if !strings.Contains(out.String(), "so only 6 of the 10 are kept") || !strings.Contains(out.String(), "named only by the whole record's sha256") {
		t.Errorf("the notice doesn't say how many are kept whole:\n%s", out.String()[max(0, len(out.String())-800):])
	}
}

// overBoundData is the record past the bound in profile's Secret, under
// whichever hashed key it was kept.
func overBoundData(cr *fakeCreator, profile string) ([]byte, bool) {
	for key, data := range cr.kept[OriginalsSecretName(inputs(0).PlatformAgent, profile)] {
		if strings.HasPrefix(key, strings.TrimSuffix(OverBoundKey, ".json")+"-") {
			return data, true
		}
	}
	return nil, false
}

// A kept record found under its name from a run before, the job's own
// running schedule, is left as it is, and nothing is kept under its name.
func TestAKeptRecordWhoseNameIsTheJobsRunningScheduleKeepsNothingThere(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob)))
	cr := &fakeCreator{made: map[string]bool{}}
	Run(context.Background(), dir, inputs(0), "", cr, &bytes.Buffer{})
	writeProfile(t, dir, "ops", string(jobsFileOf(withField(userJob, "script", `"now-a-script.py"`))))
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	name := scheduleName("ops", "nightly-drift")
	for _, records := range cr.kept {
		if _, ok := records[name]; ok {
			t.Fatalf("a record was kept under %s, the job's running schedule", name)
		}
	}
	if res.Existed != 1 || res.Created != 0 || !strings.Contains(out.String(), "left as it is: runs") {
		t.Fatalf("%+v, want the running schedule left and said so:\n%s", res, out.String())
	}
}

// A kept record carries migrated-paused too, so a reconciler from before
// the kept-only hold (a rollback past it) still holds it and leaves it out
// of the cap.
func TestAKeptRecordIsPausedForAReconcilerWithoutTheHold(t *testing.T) {
	o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(withField(userJob, "script", `"x.py"`))}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	if o.Schedule.Annotations[PausedAnnotation] != "true" {
		t.Fatalf("annotations %v, want %s", o.Schedule.Annotations, PausedAnnotation)
	}
}

// A second job with an id already taken gets a job-id annotation of its
// own, not the first job's.
func TestADuplicateIDsRecordHasItsOwnJobID(t *testing.T) {
	out := Plan([]File{{Profile: "ops", Data: jobsFileOf(userJob, withField(userJob, "prompt", `"second"`))}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
	if out[1].Schedule.Annotations[JobIDAnnotation] == "nightly-drift" {
		t.Fatalf("the duplicate's record shares the first job's id")
	}
}

// Two jobs whose names are both taken never share a kept record: two with
// no id, and a job with its duplicate, each keep a name of their own, so
// neither is dropped as "already there".
func TestTakenNamesKeepJobsApart(t *testing.T) {
	noID1 := withField(withField(userJob, "id", ""), "prompt", `"first"`)
	noID2 := withField(withField(userJob, "id", ""), "prompt", `"second"`)
	dup := withField(userJob, "prompt", `"duplicate"`)
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(noID1, noID2, userJob, dup)))
	plan := Plan([]File{{Profile: "ops", Data: jobsFileOf(noID1, noID2, userJob, dup)}}, inputs(0))
	foreign := map[string]*agentv1alpha1.AgentSchedule{}
	for i, o := range plan {
		f := &agentv1alpha1.AgentSchedule{}
		f.Name, f.UID = o.Schedule.Name, types.UID(fmt.Sprintf("uid-%d", i))
		foreign[o.Schedule.Name] = f
	}
	cr := &fakeCreator{made: map[string]bool{}, foreign: foreign}
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	if res.Created != 4 || res.Existed != 0 || len(cr.all) != 4 {
		t.Fatalf("%+v, %d made, want all four kept under names of their own:\n%s", res, len(cr.all), out.String())
	}
	ids := map[string]bool{}
	for _, s := range cr.all {
		if s.Annotations[StoreOnlyAnnotation] != string(ReasonNameTaken) {
			t.Errorf("%s: code %q, want name-taken", s.Name, s.Annotations[StoreOnlyAnnotation])
		}
		ids[s.Annotations[JobIDAnnotation]] = true
	}
	if len(ids) != 4 {
		t.Errorf("job ids %v, want four distinct", ids)
	}
}

// An unreadable file past the bound fits the record past the bound even at
// its full 64 KiB: its first OverBoundFileBytes are kept, with the whole
// file's size and sha256.
func TestABigUnreadableFilePastTheBoundIsKept(t *testing.T) {
	dir := t.TempDir()
	for i := 0; i < MaxKeptRecords; i++ {
		writeProfile(t, dir, fmt.Sprintf("p%03d", i), `{"jobs": [`)
	}
	big := `{"jobs": "` + strings.Repeat("x", OriginalMaxBytes+100)
	writeProfile(t, dir, "zz-big", big)
	cr := &fakeCreator{made: map[string]bool{}}
	Run(context.Background(), dir, inputs(0), "", cr, &bytes.Buffer{})
	data, ok := overBoundData(cr, "zz-big")
	var r struct {
		Files []struct {
			Bytes  []byte
			Size   int
			SHA256 string
		}
	}
	sum := sha256.Sum256([]byte(big))
	if !ok || json.Unmarshal(data, &r) != nil || len(r.Files) != 1 || string(r.Files[0].Bytes) != big[:OverBoundFileBytes] {
		t.Fatalf("record past the bound = %d bytes, files %d, want the big file's first %d bytes", len(data), len(r.Files), OverBoundFileBytes)
	}
	// The whole file's, not the first OriginalMaxBytes read into the Original.
	if r.Files[0].Size != len(big) || r.Files[0].SHA256 != hex.EncodeToString(sum[:]) {
		t.Errorf("size %d sha256 %s, want the whole file's %d and %x", r.Files[0].Size, r.Files[0].SHA256, len(big), sum)
	}
}
