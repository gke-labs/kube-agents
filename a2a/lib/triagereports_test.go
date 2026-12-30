package lib

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// triageReportsPath is the corpus of reports in the triage persona's formats
// (agents/triage/persona), which the Go gate, the Python gates and the bench
// delivery-contract test all read.
var triageReportsPath = filepath.Join("..", "..", "agents", "triage", "testdata", "triage_reports.json")

// triageReportCase is one report of the corpus.
type triageReportCase struct {
	Name       string            `json:"name"`
	Report     string            `json:"report"`
	Params     map[string]string `json:"params"`
	Shape      string            `json:"shape"`
	Actionable bool              `json:"actionable"`
	Text       string            `json:"text"`
}

func readTriageReports(t *testing.T) []triageReportCase {
	t.Helper()
	raw, err := os.ReadFile(triageReportsPath)
	if err != nil {
		t.Fatal(err)
	}
	var corpus struct {
		Cases []triageReportCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &corpus); err != nil {
		t.Fatal(err)
	}
	if len(corpus.Cases) == 0 {
		t.Fatal("the triage report corpus has no cases")
	}
	return corpus.Cases
}

// The triage persona's parameter values, as its card names them.
var triageReportParamValues = map[string][]string{
	"open_pull_request": {"true", "false"},
	"gitops":            {"registered", "none"},
}

// Every report of the corpus is kept under a2a-triage exactly when it is
// labelled actionable: ActionableReport, the gate the gateway and the bridge
// apply, and IncidentOffersFix under a source on the apply list (the kanban
// notifier's; a2a-triage is not on it yet), so an apply acts on it there. Each
// report kind has both an actionable report and one that is not, so a gate
// that takes everything, or nothing, of one kind fails here.
func TestTheTriageReportCorpusIsKeptExactlyWhenActionable(t *testing.T) {
	t.Parallel()
	kinds := []string{TriageReportEvent, TriageReportDrift, TriageReportStall}
	seen := map[string]map[bool]bool{}
	for _, c := range readTriageReports(t) {
		if !slices.Contains(kinds, c.Report) {
			t.Errorf("%s: report kind %q is not one of %v", c.Name, c.Report, kinds)
			continue
		}
		for name, value := range c.Params {
			if !slices.Contains(triageReportParamValues[name], value) {
				t.Errorf("%s: parameter %s=%q is not a value the persona's card names", c.Name, name, value)
			}
		}
		if seen[c.Report] == nil {
			seen[c.Report] = map[bool]bool{}
		}
		seen[c.Report][c.Actionable] = true
		if got := ActionableReport(c.Text); got != c.Actionable {
			t.Errorf("%s: ActionableReport = %v, want %v", c.Name, got, c.Actionable)
		}
		if got := IncidentOffersFix(IncidentSourceKanbanTriage, c.Text); got != c.Actionable {
			t.Errorf("%s: IncidentOffersFix(%s) = %v, want %v", c.Name, IncidentSourceKanbanTriage, got, c.Actionable)
		}
		// A lettered report is one an apply naming its second option acts on.
		if c.Shape == "lettered" && !IsIncidentApply("apply Option B", c.Text) {
			t.Errorf("%s: \"apply Option B\" is not an apply under it", c.Name)
		}
	}
	for _, kind := range kinds {
		if !seen[kind][true] || !seen[kind][false] {
			t.Errorf("report kind %s has actionable=%v and not=%v in the corpus, want both", kind, seen[kind][true], seen[kind][false])
		}
	}
}

// The corpus carries each parameter value whose wording is pinned: the event
// report with open_pull_request=true, which the persona reads as false (no
// automatic pull request: the report invites the apply reply and never says
// the pull request is being opened), and the drift report with no GitOps
// repository, which offers nothing.
func TestTheTriageReportCorpusCoversEachParameterWording(t *testing.T) {
	t.Parallel()
	var openPR, noGitops bool
	for _, c := range readTriageReports(t) {
		if strings.Contains(c.Text, "opened automatically") {
			t.Errorf("%s: says a pull request is opened automatically; nothing on the A2A path opens one", c.Name)
		}
		switch {
		case c.Report == TriageReportEvent && c.Params["open_pull_request"] == "true":
			openPR = true
			if !c.Actionable || !strings.Contains(c.Text, "reply **'apply'** to open") {
				t.Errorf("%s: want an actionable report that waits for the apply reply", c.Name)
			}
		case c.Report == TriageReportDrift && c.Params["gitops"] == "none":
			noGitops = true
			if c.Actionable || strings.Contains(c.Text, "To authorize") {
				t.Errorf("%s: want a report that offers nothing", c.Name)
			}
		}
	}
	if !openPR || !noGitops {
		t.Errorf("corpus covers open_pull_request=true: %v, gitops=none: %v; want both", openPR, noGitops)
	}
}
