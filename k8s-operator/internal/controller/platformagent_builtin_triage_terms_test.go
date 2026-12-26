package controller

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/event"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// triageTermsFixture is tests/conformance/fixtures/triage-terms-v1.json, which the gateway's
// parseTriageTerms reads too.
type triageTermsFixture struct {
	Valid []struct {
		Terms      triageTermsFixtureTerms `json:"terms"`
		Annotation string                  `json:"annotation"`
	} `json:"valid"`
	Invalid []struct {
		Why        string                   `json:"why"`
		Terms      *triageTermsFixtureTerms `json:"terms"`
		Annotation string                   `json:"annotation"`
	} `json:"invalid"`
}

type triageTermsFixtureTerms struct {
	Source            string `json:"source"`
	Profile           string `json:"profile"`
	Tier              string `json:"tier"`
	RunCap            int    `json:"runCap"`
	EpisodeObjectsCap int    `json:"episodeObjectsCap"`
}

func (f triageTermsFixtureTerms) row() builtinTriageTerms {
	return builtinTriageTerms{Source: f.Source, Profile: f.Profile, Tier: f.Tier, RunCap: f.RunCap, EpisodeObjectsCap: f.EpisodeObjectsCap}
}

func readTriageTermsFixture(t *testing.T) triageTermsFixture {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "conformance", "fixtures", "triage-terms-v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var f triageTermsFixture
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if len(f.Valid) == 0 || len(f.Invalid) == 0 {
		t.Fatal("the fixture holds no valid or no invalid terms")
	}
	return f
}

// The operator renders each of the fixture's valid terms to exactly the annotation the gateway
// parses, and refuses each invalid one it can express: one format, held from both sides.
func TestTriageTermsRenderAsTheSharedFixture(t *testing.T) {
	f := readTriageTermsFixture(t)
	for _, v := range f.Valid {
		row := v.Terms.row()
		if p := row.problem(); p != "" {
			t.Errorf("valid terms %+v refused: %s", v.Terms, p)
		}
		if got := row.annotation(); got != v.Annotation {
			t.Errorf("terms %+v render %s; want %s", v.Terms, got, v.Annotation)
		}
	}
	for _, inv := range f.Invalid {
		if inv.Terms == nil {
			continue // a malformed annotation the operator can't render at all
		}
		if p := inv.Terms.row().problem(); p == "" {
			t.Errorf("%s: terms %+v pass the operator's bounds", inv.Why, *inv.Terms)
		}
	}
}

// No shipped row carries terms the gateway would refuse.
func TestEveryShippedRowsTriageTermsAreInBounds(t *testing.T) {
	for _, row := range builtinSchedules(builtinTestAgent()) {
		if row.TriageTerms == nil {
			continue
		}
		if p := row.TriageTerms.problem(); p != "" {
			t.Errorf("row %s: triage terms %s", row.Name, p)
		}
	}
}

// A row with triage terms is rendered with the annotation and one without carries none; the
// operator puts the annotation back when it is edited or removed, and takes it off a row
// without terms, leaving other annotations (run-now) alone.
func TestTheTriageTermsAnnotationIsTheOperatorsAndPutBack(t *testing.T) {
	terms := &builtinTriageTerms{Source: "stall-watch", Profile: "triage", Tier: "unattended", RunCap: 3, EpisodeObjectsCap: 20}
	want := terms.annotation()
	g := newBuiltinRig(t, builtinTestAgent(), []builtinSchedule{
		builtinTestRow("stall-watch-canary", func(r *builtinSchedule) { r.Canary, r.TriageTerms = true, terms }),
		builtinTestRow("onboarding", nil),
	})
	g.pass(t)
	if s, ok := g.get(t, "stall-watch-canary"); !ok || s.Annotations[builtinTriageTermsAnnotation] != want {
		t.Fatalf("annotations = %v, want %s=%s", s.Annotations, builtinTriageTermsAnnotation, want)
	}
	if o, _ := g.get(t, "onboarding"); o.Annotations[builtinTriageTermsAnnotation] != "" {
		t.Fatalf("a row without terms carries %s: %v", builtinTriageTermsAnnotation, o.Annotations)
	}
	wider := builtinTriageTerms{Source: "stall-watch", Profile: "fleet-audit", Tier: "unattended", RunCap: 10, EpisodeObjectsCap: 50}.annotation()
	for name, edit := range map[string]map[string]func(map[string]string){
		"stall-watch-canary": {
			"edited":  func(a map[string]string) { a[builtinTriageTermsAnnotation] = wider },
			"removed": func(a map[string]string) { delete(a, builtinTriageTermsAnnotation) },
		},
		"onboarding": {
			"added": func(a map[string]string) { a[builtinTriageTermsAnnotation] = wider },
		},
	} {
		for how, change := range edit {
			s, _ := g.get(t, name)
			if s.Annotations == nil {
				s.Annotations = map[string]string{}
			}
			change(s.Annotations)
			s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] = "tok-1"
			if err := g.c.Update(context.Background(), s); err != nil {
				t.Fatal(err)
			}
			g.pass(t)
			s, _ = g.get(t, name)
			got, has := s.Annotations[builtinTriageTermsAnnotation]
			switch {
			case name == "onboarding" && has:
				t.Errorf("%s, %s: the annotation stayed: %q", name, how, got)
			case name != "onboarding" && got != want:
				t.Errorf("%s, %s: annotation %q; want it put back as %q", name, how, got, want)
			}
			if s.Annotations[agentv1alpha1.AgentScheduleRunNowAnnotation] != "tok-1" {
				t.Errorf("%s, %s: run-now wasn't kept: %v", name, how, s.Annotations)
			}
		}
	}
}

// setBuiltinAnnotations writes no key builtinOwnedAnnotations leaves out, so the watch predicate
// follows every annotation the operator puts back there.
func TestTheOwnedAnnotationsAreWhatTheOperatorWrites(t *testing.T) {
	applied := true
	row := builtinSchedule{StoredReport: true, TriageTerms: &builtinTriageTerms{Source: "stall-watch", Profile: "triage", Tier: "unattended", RunCap: 3, EpisodeObjectsCap: 20}}
	sched := &agentv1alpha1.AgentSchedule{}
	setBuiltinAnnotations(row, sched, &applied)
	owned := map[string]bool{}
	for _, k := range builtinOwnedAnnotations {
		owned[k] = true
	}
	if len(sched.Annotations) == 0 {
		t.Fatal("setBuiltinAnnotations wrote nothing for a row with every annotation set")
	}
	for k := range sched.Annotations {
		if !owned[k] {
			t.Errorf("setBuiltinAnnotations writes %q, which builtinOwnedAnnotations leaves out: an edit to it queues no pass", k)
		}
	}
}

// An update that changes an annotation the operator owns on a built-in (the triage terms, the
// stored-report mark, the applied suspend) queues the PlatformAgent's pass, though it bumps no
// generation, so an edited annotation is put back at once; a change to an annotation outside
// those three doesn't.
func TestAnOwnedAnnotationEditQueuesThePass(t *testing.T) {
	p := builtinAnnotationsChanged()
	sched := func(ann map[string]string) *agentv1alpha1.AgentSchedule {
		return &agentv1alpha1.AgentSchedule{ObjectMeta: metav1.ObjectMeta{Name: "stall-watch", Annotations: ann}}
	}
	terms := map[string]string{builtinTriageTermsAnnotation: `{"v":1}`}
	for name, tc := range map[string]struct {
		old, new map[string]string
		want     bool
	}{
		"changed":                 {terms, map[string]string{builtinTriageTermsAnnotation: `{"v":2}`}, true},
		"removed":                 {terms, nil, true},
		"added":                   {nil, terms, true},
		"added empty":             {nil, map[string]string{builtinTriageTermsAnnotation: ""}, true},
		"unchanged":               {terms, terms, false},
		"stored-report removed":   {map[string]string{builtinStoredReportAnnotation: builtinStoredReportRequired}, nil, true},
		"applied suspend changed": {map[string]string{builtinAppliedSuspendAnnotation: "true"}, map[string]string{builtinAppliedSuspendAnnotation: "false"}, true},
		"another annotation":      {nil, map[string]string{agentv1alpha1.AgentScheduleRunNowAnnotation: "t1"}, false},
	} {
		if got := p.Update(event.UpdateEvent{ObjectOld: sched(tc.old), ObjectNew: sched(tc.new)}); got != tc.want {
			t.Errorf("%s: queued %v, want %v", name, got, tc.want)
		}
	}
	if p.Create(event.CreateEvent{Object: sched(terms)}) || p.Delete(event.DeleteEvent{Object: sched(terms)}) {
		t.Error("a create or delete is queued by the owned-annotations predicate; the generation predicate already covers both")
	}
}
