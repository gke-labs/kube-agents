package cronmigrate

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/util/validation"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/controller"
)

// The embedded entries are the two shipped rosters, as cron_job_template.py
// compares a job: id, stripped prompt and script, skills.
func TestBuiltinJobsMatchTheShippedRosters(t *testing.T) {
	var want []builtinJob
	for _, p := range []string{"agents/platform/cron/jobs.json", "agents/chat/defaults/cron/jobs.json"} {
		data, err := os.ReadFile(filepath.Join("..", "..", "..", p))
		if err != nil {
			t.Fatal(err)
		}
		var roster struct {
			Jobs []struct {
				ID     string   `json:"id"`
				Prompt string   `json:"prompt"`
				Skills []string `json:"skills"`
				Skill  string   `json:"skill"`
				Script string   `json:"script"`
			} `json:"jobs"`
		}
		if err := json.Unmarshal(data, &roster); err != nil {
			t.Fatal(err)
		}
		for _, j := range roster.Jobs {
			skills := j.Skills
			if skills == nil && j.Skill != "" {
				skills = []string{j.Skill}
			}
			want = append(want, builtinJob{Roster: p, ID: j.ID, Prompt: strings.TrimSpace(j.Prompt), Skills: skills, Script: strings.TrimSpace(j.Script)})
		}
	}
	var got []builtinJob
	if err := json.Unmarshal(builtinJobsJSON, &got); err != nil {
		t.Fatal(err)
	}
	same := func(a, b builtinJob) bool {
		return a.Roster == b.Roster && a.ID == b.ID && a.Prompt == b.Prompt && a.Script == b.Script && slices.Equal(a.Skills, b.Skills) && len(a.Skills) == len(b.Skills)
	}
	if !slices.EqualFunc(got, want, same) {
		t.Fatalf("builtin_jobs.json is out of step with the shipped rosters: regenerate it from agents/platform/cron/jobs.json and agents/chat/defaults/cron/jobs.json (%d entries, want %d)", len(got), len(want))
	}
}

func inputs(live int) Inputs {
	return Inputs{Namespace: "kubeagents-system", Profiles: []string{"ops", "cluster"}, LiveUserSchedules: live}
}

func jobsFileOf(jobs ...string) []byte {
	return []byte(`{"jobs":[` + strings.Join(jobs, ",") + `],"updated_at":"2026-12-01T00:00:00Z"}`)
}

const userJob = `{"id":"nightly-drift","name":"Nightly drift","schedule":{"kind":"cron","expr":"0  3 * * *","display":"daily"},"prompt":"  Check the fleet for drift.  ","skills":["fleet-audit"],"max_turns":40,"enabled":true,"deliver":"local"}`

func onlyOutcome(t *testing.T, files []File, in Inputs) Outcome {
	t.Helper()
	out := Plan(files, in)
	if len(out) != 1 {
		t.Fatalf("outcomes = %+v, want one", out)
	}
	return out[0]
}

// A hand-made job becomes an unsuspended origin: user schedule with no
// creator and the migration's marks: the reconciler admits it while the
// provenance policy holds, to run at its profile's unattended tier.
func TestAJobBecomesAnUnsuspendedMigratedUserSchedule(t *testing.T) {
	o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(userJob)}}, inputs(0))
	s := o.Schedule
	if s == nil {
		t.Fatalf("skipped: %s", o.Skipped)
	}
	if s.Spec.Suspend {
		t.Errorf("a running job's migrated schedule is suspended (notes %v)", o.Notes)
	}
	if s.Labels[controller.MigratedFromLabel] != controller.MigratedFromHermesCron || s.Annotations[controller.MigratedJobIDAnnotation] != "nightly-drift" {
		t.Errorf("the marks the reconciler keys on are missing: labels %v, annotations %v", s.Labels, s.Annotations)
	}
	if s.Labels[agentv1alpha1.AgentScheduleOriginLabel] != agentv1alpha1.AgentScheduleOriginUser || s.Labels[MigratedFromLabel] != MigratedFromHermesCron {
		t.Errorf("labels = %v", s.Labels)
	}
	for _, k := range []string{agentv1alpha1.AgentScheduleCreatedByBackendAnnotation, agentv1alpha1.AgentScheduleCreatedBySubjectAnnotation, agentv1alpha1.AgentScheduleCreatedUnderPolicyAnnotation} {
		if _, ok := s.Annotations[k]; ok {
			t.Errorf("a migrated schedule names a creator (%s)", k)
		}
	}
	if s.Spec.Schedule != "0 3 * * *" || s.Spec.Prompt != "Check the fleet for drift." || s.Spec.ProfileRef.Name != "ops" ||
		!slices.Equal(s.Spec.Skills, []string{"fleet-audit"}) || s.Spec.Delivery.Mode != agentv1alpha1.AgentScheduleDeliveryLocal ||
		s.Spec.MaxTurns == nil || *s.Spec.MaxTurns != 40 || s.Spec.Script != "" {
		t.Errorf("spec = %+v", s.Spec)
	}
	if s.Namespace != "kubeagents-system" || s.Annotations[JobIDAnnotation] != "nightly-drift" || s.Annotations[JobNameAnnotation] != "Nightly drift" {
		t.Errorf("meta = %+v", s.ObjectMeta)
	}
	if errs := validation.IsDNS1123Label(s.Name); len(errs) > 0 || !strings.HasPrefix(s.Name, "user-ops-") {
		t.Errorf("name %q: %v", s.Name, errs)
	}
	if again := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(userJob)}}, inputs(0)); again.Schedule.Name != s.Name {
		t.Errorf("the name is not deterministic: %s then %s", s.Name, again.Schedule.Name)
	}
}

func withField(job, key, value string) string {
	var m map[string]json.RawMessage
	if err := json.Unmarshal([]byte(job), &m); err != nil {
		panic(err)
	}
	if value == "" {
		delete(m, key)
	} else {
		m[key] = json.RawMessage(value)
	}
	b, _ := json.Marshal(m)
	return string(b)
}

func aBuiltinID(t *testing.T) string {
	t.Helper()
	for id, entries := range builtinJobs() {
		if len(entries) > 0 {
			return id
		}
	}
	t.Fatal("no built-in ids")
	return ""
}

// Each job the import must not create is skipped with its reason.
func TestJobsTheImportCannotRunAreKeptOrSkipped(t *testing.T) {
	builtinByID := withField(userJob, "id", fmt.Sprintf("%q", aBuiltinID(t)))
	long := strings.Repeat("x", promptMaxBytes+1)
	var manySkills []string
	for i := 0; i < skillsMax+1; i++ {
		manySkills = append(manySkills, fmt.Sprintf("s%d", i))
	}
	many, _ := json.Marshal(manySkills)
	var bigSkills []string
	for i := 0; i < skillsMax; i++ {
		bigSkills = append(bigSkills, fmt.Sprintf("%02d", i)+strings.Repeat("k", 2000))
	}
	big, _ := json.Marshal(bigSkills)
	// kept is the store-only code of a job now kept as a never-run record
	// (#10783); "" is one the import still skips, until its path family
	// keeps it too.
	for name, tc := range map[string]struct {
		job, profile, why string
		kept              StoreOnlyReason
	}{
		"built-in id":          {builtinByID, "ops", "built-in", ReasonEditedBuiltin},
		"retired built-in":     {withField(userJob, "id", `"blueprint-sync"`), "ops", "built-in", ""},
		"duplicate skill":      {withField(userJob, "skills", `["x","y","x"]`), "ops", "twice", ReasonOutOfBounds},
		"never fires":          {withField(userJob, "schedule", `"0 0 30 2 *"`), "ops", "its schedule matches no date", ReasonOutOfBounds},
		"script":               {withField(userJob, "script", `"report.py"`), "ops", "script", ReasonScript},
		"no agent":             {withField(userJob, "no_agent", `true`), "ops", "script", ReasonScript},
		"one-shot that ran":    {withField(userJob, "state", `"completed"`), "ops", "already ran", ""},
		"interval":             {withField(userJob, "schedule", `{"kind":"interval","minutes":30}`), "ops", "interval", ReasonNotCron},
		"no schedule":          {withField(userJob, "schedule", ""), "ops", "no schedule", ReasonNotCron},
		"six fields":           {withField(userJob, "schedule", `"0 0 3 * * *"`), "ops", "5-field", ReasonNotCron},
		"time zone prefix":     {withField(userJob, "schedule", `"TZ=UTC 0 3 * *"`), "ops", "cron expression", ReasonOutOfBounds},
		"too often":            {withField(userJob, "schedule", `"*/1 * * * *"`), "ops", "more often", ReasonOutOfBounds},
		"unknown profile":      {userJob, "gone", "profile", ReasonUnlistedProfile},
		"no prompt":            {withField(userJob, "prompt", `"   "`), "ops", "no prompt", ReasonOutOfBounds},
		"prompt too big":       {withField(userJob, "prompt", `"`+long+`"`), "ops", "prompt is over", ReasonOutOfBounds},
		"too many skills":      {withField(userJob, "skills", string(many)), "ops", "more than", ReasonOutOfBounds},
		"skills not names":     {withField(userJob, "skills", `{"a":1}`), "ops", "skills", ReasonInvalid},
		"max_turns zero":       {withField(userJob, "max_turns", `0`), "ops", "max_turns", ReasonOutOfBounds},
		"max_turns fraction":   {withField(userJob, "max_turns", `1.5`), "ops", "max_turns", ReasonOutOfBounds},
		"max_turns over":       {withField(userJob, "max_turns", `1001`), "ops", "max_turns", ReasonOutOfBounds},
		"annotation too big":   {withField(userJob, "name", `"`+strings.Repeat("n", annotationValueMax+1)+`"`), "ops", "over", ReasonOutOfBounds},
		"object too big":       {withField(userJob, "skills", string(big)), "ops", "bytes", ReasonOutOfBounds},
		"no id":                {withField(userJob, "id", ""), "ops", "no id", ReasonInvalid},
		"not an object":        {`"just a string"`, "ops", "not a job", ReasonInvalid},
		"cron kind, bad field": {withField(userJob, "schedule", `{"kind":"once","at":"2026-12-25T00:00:00Z"}`), "ops", "\"once\"", ReasonNotCron},
	} {
		t.Run(name, func(t *testing.T) {
			o := onlyOutcome(t, []File{{Profile: tc.profile, Data: jobsFileOf(tc.job)}}, Inputs{Namespace: "ns", Profiles: []string{"ops"}})
			if tc.kept == "" {
				if o.Schedule != nil || !strings.Contains(o.Skipped, tc.why) {
					t.Errorf("outcome = %+v, want skipped for %q", o, tc.why)
				}
				return
			}
			assertKeptOnly(t, o, tc.kept, tc.why)
		})
	}
}

func TestDeliveryMapsToTheCRDsTwoModes(t *testing.T) {
	for deliver, want := range map[string]struct {
		mode     string
		lossless bool
	}{
		`"local"`:        {agentv1alpha1.AgentScheduleDeliveryLocal, true},
		`"local, local"`: {agentv1alpha1.AgentScheduleDeliveryLocal, true},
		`"chat"`:         {agentv1alpha1.AgentScheduleDeliveryChat, true},
		// Missing, empty or naming no target is local, as Hermes reads it.
		``:                {agentv1alpha1.AgentScheduleDeliveryLocal, true},
		`""`:              {agentv1alpha1.AgentScheduleDeliveryLocal, true},
		`" , "`:           {agentv1alpha1.AgentScheduleDeliveryLocal, true},
		`[""]`:            {agentv1alpha1.AgentScheduleDeliveryLocal, true},
		`"all"`:           {agentv1alpha1.AgentScheduleDeliveryLocal, false},
		`"origin"`:        {agentv1alpha1.AgentScheduleDeliveryLocal, false},
		`"slack:C123:T9"`: {agentv1alpha1.AgentScheduleDeliveryLocal, false},
		// chat keeps the run's report as local does and also posts it, so
		// local alongside chat adds nothing.
		`["local","chat"]`: {agentv1alpha1.AgentScheduleDeliveryChat, true},
		`"chat, local"`:    {agentv1alpha1.AgentScheduleDeliveryChat, true},
		// With the install's platforms unknown, a platform named bare could
		// be any of several, so it is noted, and with no home channel among
		// its targets the job runs store-only.
		`"google_chat,local"`: {agentv1alpha1.AgentScheduleDeliveryLocal, false},
	} {
		o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(withField(userJob, "deliver", deliver))}}, inputs(0))
		if o.Schedule == nil {
			t.Fatalf("%s: skipped: %s", deliver, o.Skipped)
		}
		_, noted := o.Schedule.Annotations[DeliverAnnotation]
		if o.Schedule.Spec.Delivery.Mode != want.mode || noted == want.lossless {
			t.Errorf("deliver %s: mode %s, annotated %v; want %s, annotated %v", deliver, o.Schedule.Spec.Delivery.Mode, noted, want.mode, !want.lossless)
		}
	}
}

// On an install with one chat platform, a job that delivered to that platform
// by name delivered to its home channel, which `chat` posts to: nothing is
// lost and nothing is noted. Any target the CRD still can't name is noted and
// its record kept, and so is a bare platform name on an install with two,
// where it could be either. Such a job still runs, never suspended: to the
// home channel when that was one of its targets, else store-only (#10780).
func TestTheInstallsOnlyPlatformNamedBareIsTheHomeChannel(t *testing.T) {
	const lossless, home, storeOnly = "lossless", "home", "store-only"
	for _, tc := range []struct {
		platforms []string
		deliver   string
		want      string
	}{
		{[]string{"google_chat"}, `"google_chat"`, lossless},
		{[]string{"google_chat"}, `"google_chat,local"`, lossless},
		{[]string{"google_chat"}, `["chat","google_chat"]`, lossless},
		{[]string{"google_chat"}, `"slack"`, storeOnly},
		{[]string{"google_chat"}, `"google_chat:spaces/AAA"`, storeOnly},
		// `all` is every connected platform's home channel: with one platform,
		// that is `chat`; with several or none, it can't be said.
		{[]string{"google_chat"}, `"all"`, lossless},
		{[]string{"google_chat"}, `"all,local"`, lossless},
		{[]string{"slack", "google_chat"}, `"all"`, storeOnly},
		{nil, `"all"`, storeOnly},
		{[]string{"google_chat"}, `"origin"`, storeOnly},
		{[]string{"google_chat"}, `"origin,local"`, storeOnly},
		// The home channel was one of its targets: it keeps posting there.
		{[]string{"google_chat"}, `"google_chat,origin"`, home},
		{[]string{"google_chat"}, `"chat,slack:C123"`, home},
		{nil, `"chat,origin"`, home},
		{[]string{"slack", "google_chat"}, `"slack"`, storeOnly},
		{nil, `"slack"`, storeOnly},
		// A repeated platform is two, so neither reads as the only one.
		{[]string{"google_chat", "google_chat"}, `"google_chat"`, storeOnly},
	} {
		in := inputs(0)
		in.ChatPlatforms = tc.platforms
		raw := withField(userJob, "deliver", tc.deliver)
		o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(raw)}}, in)
		if o.Schedule == nil {
			t.Fatalf("%v %s: skipped: %s", tc.platforms, tc.deliver, o.Skipped)
		}
		a := o.Schedule.Annotations
		wantMode := agentv1alpha1.AgentScheduleDeliveryChat
		if tc.want == storeOnly {
			wantMode = agentv1alpha1.AgentScheduleDeliveryLocal
		}
		_, noted := a[DeliverAnnotation]
		kept := o.Original != nil && string(o.Original.Record) == raw && o.Original.Key == o.Schedule.Name && a[OriginalSHA256Annotation] == sha256Hex(raw)
		if mode := o.Schedule.Spec.Delivery.Mode; mode != wantMode || noted != (tc.want != lossless) || kept != (tc.want != lossless) ||
			(a[StoreOnlyAnnotation] == string(ReasonUncarriedDelivery)) != (tc.want == storeOnly) || o.Schedule.Spec.Suspend {
			t.Errorf("platforms %v, deliver %s: mode %s, annotated %v, record kept %v, store-only %q, suspended %v; want %s",
				tc.platforms, tc.deliver, mode, noted, kept, a[StoreOnlyAnnotation], o.Schedule.Spec.Suspend, tc.want)
		}
		if _, ok := a[OriginalAnnotation]; ok {
			t.Errorf("%s: names a kept record before Run stored it", tc.deliver)
		}
	}
}

func sha256Hex(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

// A record over OriginalMaxBytes keeps only its sha256, with a note; the
// job still imports.
func TestAnOversizedRecordKeepsOnlyItsHash(t *testing.T) {
	raw := withField(withField(userJob, "deliver", `"origin"`), "origin", `{"platform":"slack","chat_id":"C1","pad":"`+strings.Repeat("x", OriginalMaxBytes)+`"}`)
	o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(raw)}}, inputs(0))
	if o.Schedule == nil {
		t.Fatalf("skipped: %s", o.Skipped)
	}
	if o.Original == nil || o.Original.Record != nil || o.Schedule.Annotations[OriginalSHA256Annotation] != sha256Hex(raw) ||
		!strings.Contains(strings.Join(o.Notes, "; "), "only its sha256 is kept") {
		t.Errorf("original %+v, sha %q, notes %v", o.Original != nil, o.Schedule.Annotations[OriginalSHA256Annotation], o.Notes)
	}
}

// Hermes posts a bare platform to the job's origin when the platform has no
// home channel and the origin is on it, so for such a job, or one whose
// origin can't be read, the bare platform may not be the home channel and is
// noted, and runs store-only. `all` has no such fallback: it is every
// platform with a home channel.
func TestABarePlatformTheJobsOriginIsOnIsNoted(t *testing.T) {
	for _, tc := range []struct {
		deliver, origin string
		lossless        bool
	}{
		{`"google_chat"`, `{"platform":"google_chat","chat_id":"spaces/DM1"}`, false},
		{`"google_chat,local"`, `{"platform":"google_chat","chat_id":"spaces/DM1"}`, false},
		{`"google_chat"`, `{"platform":"slack","chat_id":"D1"}`, true},
		{`"google_chat"`, `"google_chat"`, false},
		{`"google_chat"`, `{"chat_id":"spaces/DM1"}`, false},
		{`"google_chat"`, `null`, true},
		{`"all"`, `{"platform":"google_chat","chat_id":"spaces/DM1"}`, true},
		{`"chat"`, `{"platform":"google_chat","chat_id":"spaces/DM1"}`, true},
	} {
		in := inputs(0)
		in.ChatPlatforms = []string{"google_chat"}
		job := withField(withField(userJob, "deliver", tc.deliver), "origin", tc.origin)
		o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(job)}}, in)
		if o.Schedule == nil {
			t.Fatalf("%s from %s: skipped: %s", tc.deliver, tc.origin, o.Skipped)
		}
		// Noted, it runs store-only (#10780): its only target may not be the
		// home channel.
		_, noted := o.Schedule.Annotations[DeliverAnnotation]
		want := agentv1alpha1.AgentScheduleDeliveryChat
		if !tc.lossless {
			want = agentv1alpha1.AgentScheduleDeliveryLocal
		}
		if o.Schedule.Spec.Delivery.Mode != want || noted == tc.lossless || o.Schedule.Spec.Suspend {
			t.Errorf("deliver %s, origin %s: mode %s, annotated %v, suspended %v; want %s, annotated %v, not suspended",
				tc.deliver, tc.origin, o.Schedule.Spec.Delivery.Mode, noted, o.Schedule.Spec.Suspend, want, !tc.lossless)
		}
	}
}

// What the CRD cannot hold is kept for the person reading or adopting it.
func TestWhatTheCRDCannotHoldIsAnnotated(t *testing.T) {
	job := withField(withField(withField(userJob, "enabled", `false`), "model", `"big-model"`), "risk", `"low"`)
	in := inputs(0)
	in.Timezones = map[string]string{"ops": "Europe/Paris"}
	o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(job)}}, in)
	a := o.Schedule.Annotations
	if a[TimezoneAnnotation] != "Europe/Paris" || a[PausedAnnotation] != "true" || a[DroppedAnnotation] != "model,risk" || len(o.Notes) != 3 {
		t.Errorf("annotations %v, notes %v", a, o.Notes)
	}
	for _, pausedJob := range []string{withField(userJob, "state", `"paused"`), withField(userJob, "paused_at", `"2026-12-01T00:00:00Z"`)} {
		if o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(pausedJob)}}, inputs(0)); o.Schedule.Annotations[PausedAnnotation] != "true" {
			t.Errorf("%s is not read as paused", pausedJob)
		}
	}
}

// A paused job stays paused, and a job whose schedule was read in another
// time zone is suspended rather than fire at another hour (a schedule is read
// in UTC, and only adopting it changes its schedule). A job in UTC runs.
func TestAPausedOrOtherTimeZoneJobIsSuspended(t *testing.T) {
	for _, tc := range []struct {
		name    string
		job     string
		tz      string
		suspend bool
	}{
		{"running, UTC", userJob, "", false},
		{"running, UTC named", userJob, "UTC", false},
		{"disabled", withField(userJob, "enabled", `false`), "", true},
		{"state paused", withField(userJob, "state", `"paused"`), "", true},
		{"paused_at set", withField(userJob, "paused_at", `"2026-12-01T00:00:00Z"`), "", true},
		{"another time zone", userJob, "America/Toronto", true},
		// It runs store-only rather than wait (#10780).
		{"a delivery the CRD can't carry", withField(userJob, "deliver", `"telegram:12345"`), "", false},
		{"delivery to the home channel", withField(userJob, "deliver", `"chat"`), "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			in := inputs(0)
			if tc.tz != "" {
				in.Timezones = map[string]string{"ops": tc.tz}
			}
			o := onlyOutcome(t, []File{{Profile: "ops", Data: jobsFileOf(tc.job)}}, in)
			if o.Schedule.Spec.Suspend != tc.suspend {
				t.Fatalf("suspend = %v, want %v (notes %v)", o.Schedule.Spec.Suspend, tc.suspend, o.Notes)
			}
			if tc.suspend && !strings.Contains(strings.Join(o.Notes, "; "), "suspended") {
				t.Errorf("no note says why it is suspended: %v", o.Notes)
			}
		})
	}
}

// A bad file is that profile's alone; a bare list reads; a repeated id in a
// file keeps the first; the same id in two profiles is two schedules.
func TestFilesAndDuplicates(t *testing.T) {
	out := Plan([]File{
		{Profile: "broken", Data: []byte(`{"jobs": [`)},
		{Profile: "cluster", Data: []byte(`[` + userJob + `]`)},
		{Profile: "ops", Data: jobsFileOf(userJob, withField(userJob, "prompt", `"Second."`))},
		{Profile: "unread", Err: errors.New("unread.json is not a regular file")},
	}, inputs(0))
	var got []string
	names := map[string]bool{}
	for _, o := range out {
		if o.Schedule != nil && o.Schedule.Annotations[StoreOnlyAnnotation] != "" {
			got = append(got, "kept "+o.Profile+": "+o.Schedule.Annotations[StoreOnlyAnnotation])
		} else if o.Schedule != nil {
			got = append(got, "created "+o.Profile)
			names[o.Schedule.Name] = true
		} else {
			got = append(got, "skipped "+o.Profile+": "+o.Skipped)
		}
	}
	want := []string{
		"skipped broken: the profile's cron/jobs.json is unreadable: not a jobs object or list",
		"created cluster",
		"created ops",
		"kept ops: invalid",
		"skipped unread: the profile's cron/jobs.json is unreadable: unread.json is not a regular file",
	}
	if !slices.Equal(got, want) {
		t.Errorf("outcomes:\n%s\nwant:\n%s", strings.Join(got, "\n"), strings.Join(want, "\n"))
	}
	// The second job with ops' id is kept under a name of its own.
	if len(names) != 2 {
		t.Errorf("the same id in two profiles made %d names", len(names))
	}
}

// The import creates at most the install's cap minus the user schedules it
// already has, in profile then file order, and skips the rest; a schedule
// the API server refuses takes no place, so the next job gets it.
func TestTheCapLimitsWhatIsCreated(t *testing.T) {
	var jobs []string
	for i := 0; i < 5; i++ {
		jobs = append(jobs, withField(userJob, "id", fmt.Sprintf(`"job-%d"`, i)))
	}
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(jobs...)))
	for live, want := range map[int]int{0: 5, controller.MaxUserSchedules - 2: 2, controller.MaxUserSchedules: 0, controller.MaxUserSchedules + 3: 0} {
		cr := &fakeCreator{made: map[string]bool{}}
		var out bytes.Buffer
		// Past the cap a job is kept, never run (#10783), not lost: every
		// job is made, the extras as kept-only records.
		if code, res := Run(context.Background(), dir, inputs(live), "", cr, &out); code != 0 || res.Created != 5 || res.Skipped != 0 || len(res.StoreOnly) != 5-want {
			t.Errorf("live %d: code %d, %+v, want %d running and %d kept:\n%s", live, code, res, want, 5-want, out.String())
		}
		for i := 0; i < want; i++ {
			if !cr.made[scheduleName("ops", fmt.Sprintf("job-%d", i))] {
				t.Errorf("live %d: job %d not created (out of file order)", live, i)
			}
		}
		if want < 5 && !strings.Contains(out.String(), CapReason) {
			t.Errorf("live %d: no cap skip logged:\n%s", live, out.String())
		}
	}
	// One place left, and the first job is refused by the API server: the
	// second job takes the place.
	cr := &fakeCreator{made: map[string]bool{}, invalid: scheduleName("ops", "job-0")}
	var out bytes.Buffer
	_, res := Run(context.Background(), dir, inputs(controller.MaxUserSchedules-1), "", cr, &out)
	// job-0's kept record has its name, so the API server refuses that too:
	// a skip. job-1 runs; the rest are kept past the cap.
	if res.Created != 4 || res.Skipped != 1 || !cr.made[scheduleName("ops", "job-1")] || len(res.StoreOnly) != 3 {
		t.Errorf("a refused object kept its place: %+v:\n%s", res, out.String())
	}
}

func TestLongProfileNamesStayValidNames(t *testing.T) {
	profile := strings.Repeat("Very_Long.Profile", 6)
	n := scheduleName(profile, "x")
	if errs := validation.IsDNS1123Label(n); len(errs) > 0 {
		t.Fatalf("%q: %v", n, errs)
	}
	if scheduleName(profile, "x") == scheduleName(profile, "y") || scheduleName("a", "b-c") == scheduleName("a-b", "c") {
		t.Error("names collide")
	}
}

// fakeCreator remembers what it created, answers AlreadyExists for a name it
// has, and fails a name it is told to.
type fakeCreator struct {
	made    map[string]bool
	fail    string
	invalid string
	// invalidErr, when set, is the Invalid error returned for invalid.
	invalidErr error
	// invalidRunning refuses, as Invalid, every schedule that isn't a
	// kept-only record.
	invalidRunning bool
	// kept is each Secret's records; full refuses every new key (the
	// Secret's budget spent), keepErr fails every keep, and order logs
	// each keep and create, to check a record is kept before its schedule.
	kept    map[string]map[string][]byte
	full    bool
	keepErr error
	order   []string
	// objs, when set, keeps each created schedule.
	objs map[string]*agentv1alpha1.AgentSchedule
	// all keeps every created schedule, for Existing; foreign is objects
	// that hold names already, made by someone else.
	all     map[string]*agentv1alpha1.AgentSchedule
	foreign map[string]*agentv1alpha1.AgentSchedule
}

func (f *fakeCreator) Existing(_ context.Context, _, name string) (*agentv1alpha1.AgentSchedule, error) {
	if s, ok := f.foreign[name]; ok {
		return s.DeepCopy(), nil
	}
	if s, ok := f.all[name]; ok {
		return s.DeepCopy(), nil
	}
	return nil, apierrors.NewNotFound(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, name)
}

func (f *fakeCreator) KeepOriginal(_ context.Context, _, name, key string, record []byte) (bool, error) {
	f.order = append(f.order, "keep "+key)
	if f.keepErr != nil {
		return false, f.keepErr
	}
	if have, ok := f.kept[name][key]; ok {
		if !bytes.Equal(have, record) {
			return false, ErrOriginalDiffers
		}
		return true, nil
	}
	if f.full {
		return false, nil
	}
	if f.kept == nil {
		f.kept = map[string]map[string][]byte{}
	}
	if f.kept[name] == nil {
		f.kept[name] = map[string][]byte{}
	}
	f.kept[name][key] = record
	return true, nil
}

func (f *fakeCreator) Create(_ context.Context, s *agentv1alpha1.AgentSchedule) error {
	f.order = append(f.order, "create "+s.Name)
	if s.Name == f.fail {
		return errors.New("the API server is unavailable")
	}
	if s.Name == f.invalid && f.invalidErr != nil && keptOnlyCode(s) == "" {
		// Only the schedule that would run: its kept record is made.
		return f.invalidErr
	}
	if (s.Name == f.invalid && f.invalidErr == nil) || (f.invalidRunning && keptOnlyCode(s) == "") {
		return apierrors.NewInvalid(schema.GroupKind{Group: "kubeagents.x-k8s.io", Kind: "AgentSchedule"}, s.Name, nil)
	}
	if f.made[s.Name] || f.foreign[s.Name] != nil {
		return apierrors.NewAlreadyExists(schema.GroupResource{Group: "kubeagents.x-k8s.io", Resource: "agentschedules"}, s.Name)
	}
	f.made[s.Name] = true
	if f.all == nil {
		f.all = map[string]*agentv1alpha1.AgentSchedule{}
	}
	f.all[s.Name] = s.DeepCopy()
	if f.objs != nil {
		f.objs[s.Name] = s.DeepCopy()
	}
	return nil
}

func writeProfile(t *testing.T, dir, profile, jobs string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Join(dir, profile, "cron"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, profile, jobsFile), []byte(jobs), 0o644); err != nil {
		t.Fatal(err)
	}
}

// Running it again creates nothing: each name already exists, and an
// existing schedule (adopted or not) is left as it is.
func TestRunningAgainCreatesNothing(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob, withField(userJob, "id", `"second"`))))
	cr := &fakeCreator{made: map[string]bool{}}
	var first, second bytes.Buffer
	if code, _ := Run(context.Background(), dir, inputs(0), "", cr, &first); code != 0 {
		t.Fatalf("first run = %d:\n%s", code, first.String())
	}
	if code, _ := Run(context.Background(), dir, inputs(0), "", cr, &second); code != 0 || !strings.Contains(second.String(), "0 created, 2 already there") {
		t.Fatalf("second run = %d:\n%s", code, second.String())
	}
	if len(cr.made) != 2 {
		t.Errorf("made %d", len(cr.made))
	}
}

// A failed create makes the run fail, so the operator runs it again; the
// others are still created.
func TestAFailedCreateFailsTheRun(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob, withField(userJob, "id", `"second"`))))
	failing := scheduleName("ops", "nightly-drift")
	cr := &fakeCreator{made: map[string]bool{}, fail: failing}
	var out bytes.Buffer
	if code, _ := Run(context.Background(), dir, inputs(0), "", cr, &out); code != 1 || len(cr.made) != 1 || !strings.Contains(out.String(), "failed "+failing) {
		t.Fatalf("code %d, made %v:\n%s", code, cr.made, out.String())
	}
}

// The volume is the agent's to write: a jobs.json that is a symlink out of
// the profiles directory (to the Job's own token, say) is never read, nor a
// FIFO, nor a file over the bound.
func TestReadingTheVolumeStaysInsideItAndBounded(t *testing.T) {
	outside := t.TempDir()
	secret := filepath.Join(outside, "token")
	if err := os.WriteFile(secret, []byte(`[{"id":"leak","schedule":"0 3 * * *","prompt":"SECRET-TOKEN"}]`), 0o600); err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "escape", "cron"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(secret, filepath.Join(dir, "escape", jobsFile)); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "fifo", "cron"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Mkfifo(filepath.Join(dir, "fifo", jobsFile), 0o644); err != nil {
		t.Fatal(err)
	}
	writeProfile(t, dir, "huge", strings.Repeat(" ", fileMaxBytes+1))
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob)))
	if err := os.WriteFile(filepath.Join(dir, "ops", configFile), []byte("timezone: America/Toronto\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	writeProfile(t, dir, "cluster", string(jobsFileOf(withField(userJob, "id", `"other"`))))
	if err := os.MkdirAll(filepath.Join(dir, "empty"), 0o755); err != nil {
		t.Fatal(err)
	}

	snap := TakeSnapshot(dir)
	if snap.DirErr != "" {
		t.Fatal(snap.DirErr)
	}
	files, tz := snap.files("Asia/Tokyo")
	read := map[string]File{}
	for _, f := range files {
		read[f.Profile] = f
		if strings.Contains(string(f.Data), "SECRET-TOKEN") {
			t.Fatalf("read a file outside the profiles directory through %s", f.Profile)
		}
	}
	for _, p := range []string{"escape", "fifo", "huge"} {
		if read[p].Err == nil {
			t.Errorf("%s was read: %q", p, read[p].Data)
		}
	}
	if _, ok := read["empty"]; ok {
		t.Error("a profile with no cron/jobs.json produced a file")
	}
	if read["ops"].Err != nil || read["cluster"].Err != nil {
		t.Errorf("good files unread: %v %v", read["ops"].Err, read["cluster"].Err)
	}
	if tz["ops"] != "America/Toronto" || tz["cluster"] != "Asia/Tokyo" {
		t.Errorf("time zones = %v", tz)
	}
}

// An object the API server refuses would be refused on every run: it is a
// skip, so the import still finishes rather than failing forever.
func TestAnObjectTheAPIServerRefusesIsSkippedNotRetried(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob, withField(userJob, "id", `"second"`))))
	cr := &fakeCreator{made: map[string]bool{}, invalid: scheduleName("ops", "nightly-drift")}
	var out bytes.Buffer
	if code, _ := Run(context.Background(), dir, inputs(0), "", cr, &out); code != 0 || len(cr.made) != 1 || !strings.Contains(out.String(), "1 created, 0 already there, 1 skipped") {
		t.Fatalf("code %d, made %v:\n%s", code, cr.made, out.String())
	}
}

// A job id is the agent's to write: a newline in it cannot forge a line of
// the Job's log, which is how an operator audits what was imported.
func TestAgentWrittenNamesCannotForgeLogLines(t *testing.T) {
	dir := t.TempDir()
	forged := "x\ncreated user-forged from \"ops\"/\"y\" (runs at its profile's unattended tier)"
	id, _ := json.Marshal(forged)
	writeProfile(t, dir, "ops", string(jobsFileOf(withField(userJob, "id", string(id)), withField(withField(userJob, "id", `"z\nfake"`), "script", `"s.py"`))))
	// A profile directory name can hold a newline too.
	writeProfile(t, dir, "p\ncreated user-from-dir", string(jobsFileOf(userJob)))
	var out bytes.Buffer
	_, _ = Run(context.Background(), dir, inputs(0), "", &fakeCreator{made: map[string]bool{}}, &out)
	for _, line := range strings.Split(out.String(), "\n") {
		if strings.HasPrefix(line, "created user-forged") || strings.HasPrefix(line, "fake") || strings.HasPrefix(line, "created user-from-dir") {
			t.Fatalf("a forged log line:\n%s", out.String())
		}
	}
}

// A built-in is never imported, but one whose content is not this release's
// template (an edit, or an older release's copy) is named in the result, so
// an edit the person made is not lost unseen; the image's filled SOP pins
// are not a difference.
func TestADifferingBuiltinIsNamedInTheResult(t *testing.T) {
	var pinned, plain builtinJob
	for _, js := range builtinJobs() {
		for _, j := range js {
			switch {
			case strings.Contains(j.Prompt, "{sop-line-count}"):
				pinned = j
			case j.Script == "" && plain.ID == "":
				plain = j
			}
		}
	}
	job := func(b builtinJob, prompt string) string {
		p, _ := json.Marshal(prompt)
		sk, _ := json.Marshal(b.Skills)
		return fmt.Sprintf(`{"id":%q,"schedule":{"kind":"cron","expr":"0 3 * * *"},"prompt":%s,"skills":%s}`, b.ID, p, sk)
	}
	reskilled := plain
	reskilled.Skills = append(slices.Clone(plain.Skills), "my-own-skill")
	jobs := []string{job(plain, plain.Prompt), job(plain, "My own version.")}
	if pinned.ID != "" {
		filled := strings.ReplaceAll(strings.ReplaceAll(pinned.Prompt, "{sop-line-count}", "412"), "{section-line-range}", "120-188")
		jobs = append(jobs, job(pinned, filled))
	}
	dir := t.TempDir()
	// Two profiles, so the same id appears once per file.
	writeProfile(t, dir, "ops", string(jobsFileOf(jobs[0])))
	// The same prompt and script with other skills differs too.
	writeProfile(t, dir, "skills", string(jobsFileOf(job(reskilled, plain.Prompt))))
	writeProfile(t, dir, "cluster", string(jobsFileOf(append([]string{jobs[1]}, jobs[2:]...)...)))
	var out bytes.Buffer
	code, res := Run(context.Background(), dir, inputs(0), "", &fakeCreator{made: map[string]bool{}}, &out)
	// Each edited copy is kept, never run (#10783), and named; the unedited
	// ones are dropped, as the built-in row covers them.
	if code != 0 || res.Created != 2 || !slices.Equal(res.DifferingBuiltins, []string{"cluster/" + plain.ID, "skills/" + plain.ID}) ||
		!slices.Equal(res.StoreOnly, res.DifferingBuiltins) {
		t.Fatalf("code %d, result %+v:\n%s", code, res, out.String())
	}
	if !strings.Contains(out.String(), "differs from this release's template") {
		t.Errorf("the log does not name the differing built-in:\n%s", out.String())
	}
}

// The result fits a pod's termination message, dropping names it must and
// counting what it dropped.
func TestTheResultFitsATerminationMessage(t *testing.T) {
	r := Result{Created: 1}
	for i := 0; i < 400; i++ {
		r.DifferingBuiltins = append(r.DifferingBuiltins, fmt.Sprintf("profile-%03d/some-long-built-in-job-id", i))
	}
	b := r.JSON()
	var back Result
	if err := json.Unmarshal(b, &back); err != nil || len(b) > resultMaxBytes {
		t.Fatalf("%d bytes: %v", len(b), err)
	}
	if back.Created != 1 || back.DifferingBuiltinsOmitted == 0 || len(back.DifferingBuiltins)+back.DifferingBuiltinsOmitted != 400 {
		t.Errorf("result %d names, %d omitted", len(back.DifferingBuiltins), back.DifferingBuiltinsOmitted)
	}
}

// A job created suspended for its time zone is named in the result, so the
// operator can show it as waiting for adoption; one paused in UTC, or one
// that was already there, is not.
func TestTheResultNamesJobsSuspendedForTheirTimeZone(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob, withField(withField(userJob, "id", `"paused-one"`), "enabled", `false`))))
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	code, res := Run(context.Background(), dir, inputs(0), "America/Toronto", cr, &out)
	if code != 0 || res.Created != 2 {
		t.Fatalf("code %d, result %+v:\n%s", code, res, out.String())
	}
	if len(res.SuspendedNonUTC) != 2 || res.SuspendedNonUTC[0] != "ops/nightly-drift" {
		t.Fatalf("suspendedNonUTC = %v, want both jobs read in America/Toronto", res.SuspendedNonUTC)
	}
	if _, res = Run(context.Background(), dir, inputs(0), "America/Toronto", cr, &out); res.Existed != 2 || len(res.SuspendedNonUTC) != 0 {
		t.Fatalf("a second run: %+v; nothing was created, so nothing is named", res)
	}
	utc := t.TempDir()
	writeProfile(t, utc, "ops", string(jobsFileOf(withField(userJob, "enabled", `false`))))
	if _, res = Run(context.Background(), utc, inputs(0), "", &fakeCreator{made: map[string]bool{}}, &out); res.Created != 1 || len(res.SuspendedNonUTC) != 0 {
		t.Fatalf("a job paused in UTC: %+v", res)
	}
}

// Every name list shrinks to fit, the longest first, and counts what it drops.
func TestTheResultFitsWithBothLists(t *testing.T) {
	r := Result{Created: 1}
	for i := 0; i < 300; i++ {
		r.DifferingBuiltins = append(r.DifferingBuiltins, fmt.Sprintf("profile-%03d/some-long-built-in-job-id", i))
		r.SuspendedNonUTC = append(r.SuspendedNonUTC, fmt.Sprintf("profile-%03d/some-long-local-job-id", i))
		r.StoreOnly = append(r.StoreOnly, fmt.Sprintf("profile-%03d/some-long-store-only-id", i))
	}
	b := r.JSON()
	var back Result
	if err := json.Unmarshal(b, &back); err != nil || len(b) > resultMaxBytes {
		t.Fatalf("%d bytes: %v", len(b), err)
	}
	if len(back.DifferingBuiltins)+back.DifferingBuiltinsOmitted != 300 || len(back.SuspendedNonUTC)+back.SuspendedNonUTCOmitted != 300 ||
		len(back.StoreOnly)+back.StoreOnlyOmitted != 300 || len(back.SuspendedNonUTC) == 0 || len(back.DifferingBuiltins) == 0 || len(back.StoreOnly) == 0 {
		t.Errorf("result: %d+%d differing, %d+%d suspended, %d+%d store-only", len(back.DifferingBuiltins), back.DifferingBuiltinsOmitted,
			len(back.SuspendedNonUTC), back.SuspendedNonUTCOmitted, len(back.StoreOnly), back.StoreOnlyOmitted)
	}
}

// A Hermes delivery keyword or a channel id given as a chat platform would
// read real targets as the home channel and carry them without a note, so
// Apply refuses the whole import before it writes anything.
func TestChatPlatformsRefusesWhatIsNotAPlatform(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(withField(userJob, "deliver", `"origin"`))))
	for _, p := range []string{"local", "chat", "all", "origin", "slack:C123", "ALL", "Local", "bot-chat", "bot-chat:ops"} {
		in := inputs(0)
		in.ChatPlatforms = []string{"slack", p}
		cr := &fakeCreator{made: map[string]bool{}}
		var out bytes.Buffer
		code, _ := Apply(context.Background(), TakeSnapshot(dir), "", in, cr, &out)
		if code != 1 || !strings.Contains(out.String(), "is not a platform") || len(cr.order) != 0 {
			t.Errorf("chat platforms slack,%s: exit %d, writes %v, output %q; want 1, a refusal and no writes", p, code, cr.order, out.String())
		}
	}
}
