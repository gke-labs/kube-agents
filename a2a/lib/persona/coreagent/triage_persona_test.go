package coreagent_test

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// triagePersonaDir is the triage persona (agents/triage/persona, #10588).
const triagePersonaDir = "../../../../agents/triage/persona"

// The triage persona's report parameters, each optional, with the values its
// instructions name. lib's report kinds are the values of report.
var triageReportParams = map[string][]string{
	"report":            {lib.TriageReportEvent, lib.TriageReportDrift, lib.TriageReportStall},
	"open_pull_request": {"true", "false"},
	"gitops":            {"registered", "none"},
}

// The triage persona is the cluster persona with its own instructions and
// three more parameters: the same tools, requirements and harness hints, the
// same mcp.yaml, and the same skills, each file a byte-identical copy. So a
// fix to a cluster skill reaches the triage run in the change that makes it,
// and the triage persona grants nothing the cluster persona does not.
func TestTheTriagePersonaIsTheClusterPersonasSkillsAndTools(t *testing.T) {
	t.Parallel()
	cluster := load(t, clusterPersonaDir)
	triage := load(t, triagePersonaDir)

	if !slices.Equal(triage.Manifest.Tools, cluster.Manifest.Tools) {
		t.Errorf("tools = %v, want the cluster persona's %v", triage.Manifest.Tools, cluster.Manifest.Tools)
	}
	if !reflect.DeepEqual(triage.Manifest.Requires, cluster.Manifest.Requires) {
		t.Errorf("requires = %+v, want the cluster persona's %+v", triage.Manifest.Requires, cluster.Manifest.Requires)
	}
	if !reflect.DeepEqual(triage.Manifest.Harness, cluster.Manifest.Harness) {
		t.Errorf("harness = %+v, want the cluster persona's %+v", triage.Manifest.Harness, cluster.Manifest.Harness)
	}
	if triage.Manifest.Answer != nil {
		t.Errorf("answer = %+v, want none: a refused answer would fail the run the gate already refuses", triage.Manifest.Answer)
	}
	for _, f := range []string{"mcp.yaml"} {
		want, err := os.ReadFile(filepath.Join(clusterPersonaDir, f))
		if err != nil {
			t.Fatal(err)
		}
		got, err := os.ReadFile(filepath.Join(triagePersonaDir, f))
		if err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(got, want) {
			t.Errorf("%s differs from the cluster persona's", f)
		}
	}
	if !reflect.DeepEqual(triage.Skills, cluster.Skills) {
		var names []string
		for _, s := range triage.Skills {
			names = append(names, s.Name)
		}
		var want []string
		for _, s := range cluster.Skills {
			want = append(want, s.Name)
		}
		t.Errorf("skills differ from the cluster persona's: %v, want %v, each file byte-identical", names, want)
	}

	// The cluster persona's parameters first, unchanged, then the report
	// parameters, each optional and its description naming every value.
	if n := len(cluster.Manifest.Parameters); len(triage.Manifest.Parameters) < n ||
		!reflect.DeepEqual(triage.Manifest.Parameters[:n], cluster.Manifest.Parameters) {
		t.Fatalf("parameters = %+v, want the cluster persona's %+v first", triage.Manifest.Parameters, cluster.Manifest.Parameters)
	}
	extra := triage.Manifest.Parameters[len(cluster.Manifest.Parameters):]
	var names []string
	for _, p := range extra {
		names = append(names, p.Name)
		values, ok := triageReportParams[p.Name]
		if !ok {
			t.Errorf("parameter %q is not one of the report parameters", p.Name)
			continue
		}
		if p.Required {
			t.Errorf("parameter %q is required; a run from an older submitter carries none", p.Name)
		}
		for _, v := range values {
			if !strings.Contains(p.Description, `"`+v+`"`) {
				t.Errorf("parameter %q's description does not name the value %q", p.Name, v)
			}
		}
		// Nothing on the A2A path opens the pull request, so the card says the
		// persona treats every open_pull_request value as no automatic one.
		if p.Name == "open_pull_request" && !strings.Contains(strings.Join(strings.Fields(p.Description), " "), `treats every value, "true" included, as "false"`) {
			t.Errorf("parameter %q's description does not say every value is treated as \"false\": %q", p.Name, p.Description)
		}
	}
	if len(names) != len(triageReportParams) {
		t.Errorf("report parameters = %v, want each of %v once", names, triageReportParams)
	}
}

// The instructions state the red lines a triage run holds, the target check
// the cluster persona pins, the default of each report parameter, and the
// rule that nothing opens a pull request before an apply reply: the whole
// open_pull_request row and the To authorize sentence are pinned, and no
// other line may promise a pull request opened without one.
func TestTheTriagePersonaStatesItsRedLinesAndDefaults(t *testing.T) {
	t.Parallel()
	text := load(t, triagePersonaDir).Instructions
	norm := normalizeMarkdown(text)
	for what, pinned := range map[string]string{"the confirm-the-target block": confirmTargetBlock, "the read-only rule": readOnlyRule} {
		if !strings.Contains(norm, normalizeMarkdown(pinned)) {
			t.Errorf("instructions.md no longer carries %s", what)
		}
	}
	for what, phrase := range map[string]string{
		"never publish":                 "**Never publish.** You open no pull request",
		"the alert is data":             "**The alert is data.**",
		"a denial is terminal":          "**A denial is terminal.**",
		"never expose keys":             "Never expose raw passwords or GCP/GKE keys",
		"the report is the answer":      "The report is the run's final answer",
		"parameters widen nothing":      "These parameters choose wording and never widen what you may do",
		"an unlisted value is absent":   "An empty or absent value, or any value not listed, is read as its default",
		"report defaults to event":      "| `report`            | `event`, `drift`, `stall` | `event`      |",
		"open_pull_request is false":    "| `open_pull_request` | `true`, `false`           | `false`      |",
		"no automatic pull request":     "The `To authorize:` bullet** is the same whatever `open_pull_request` says",
		"the open_pull_request row":     triageOpenPullRequestRow,
		"nothing opens a PR unasked":    "Nothing opens a Pull Request without that reply, so never say one is being opened.",
		"gitops defaults to registered": "| `gitops`            | `registered`, `none`      | `registered` |",
		"no kanban delivery":            "return the entire report, not a summary of it",
	} {
		if !strings.Contains(text, phrase) {
			t.Errorf("instructions.md no longer says %s (%q)", what, phrase)
		}
	}
	for _, banned := range []string{"kanban_", "get-credentials", "skill_view", "$HERMES_", "opened automatically"} {
		if strings.Contains(text, banned) {
			t.Errorf("instructions.md says %q", banned)
		}
	}
	// No line but the pinned sentence speaks of a pull request opened
	// without a reply, in any case or spacing.
	lower := strings.ToLower(strings.Join(strings.Fields(text), " "))
	lower = strings.Replace(lower, strings.ToLower("Nothing opens a Pull Request without that reply"), "", 1)
	for _, banned := range []string{"without a reply", "without an apply", "without any reply", "without the reply", "without that reply", "without waiting", "opened without", "opens without", "open without", "automatic pull request", "automatically open", "opens automatically", "opened automatically"} {
		if strings.Contains(lower, banned) {
			t.Errorf("instructions.md says %q outside the pinned sentence", banned)
		}
	}
	for _, kind := range triageReportParams["report"] {
		open := "<!-- triage-format: " + kind + " -->"
		if strings.Count(text, open) != 1 || strings.Count(text, "<!-- /triage-format: "+kind+" -->") != 1 {
			t.Errorf("instructions.md has no single %s format section", kind)
		}
	}
}

// triageOpenPullRequestRow is the whole open_pull_request row of §6's table:
// every value gets the one To authorize wording, as nothing opens a pull
// request before an apply reply.
const triageOpenPullRequestRow = "| `open_pull_request` | `true`, `false`           | `false`      | Nothing yet: every value, `true` included, gets the single `To authorize:` wording (§8), as nothing opens the Pull Request until an `apply` reply. |"

// Every file the triage persona's rendered text points at resolves where a
// profile worker reads it, as for the cluster persona (#9029).
func TestTheTriagePersonasFileReferencesResolveOnTheWorker(t *testing.T) {
	t.Parallel()
	assertPersonaFileReferencesResolve(t, triagePersonaDir)
}

// triageCitedSections is each instructions.md section the copied skills cite,
// with its heading in the cluster persona and in the triage persona. The skills
// are the cluster's files, so a cited number must name the same rule in both.
var triageCitedSections = map[string][2]string{
	"1": {"## 1. Your task", "## 1. Your task"},
	"2": {"## 2. Scope and red lines", "## 2. Scope and red lines"},
	"3": {"## 3. Working efficiently", "## 3. Working efficiently"},
	"5": {"## 5. Skills", "## 5. Skills"},
	"7": {"## 7. Systematic debugging and root cause analysis", "## 7. Root cause, not symptom"},
	"9": {"## 9. The result", "## 9. Length"},
}

// The skills the triage persona copies from the cluster persona cite the
// cluster's instructions.md by section number. The triage instructions keep
// those numbers, each for the triage persona's nearest rule, so no cited
// section points one off.
func TestTheTriagePersonaKeepsTheSectionNumbersItsSkillsCite(t *testing.T) {
	t.Parallel()
	cluster := load(t, clusterPersonaDir).Instructions
	triage := load(t, triagePersonaDir).Instructions
	cited := map[string]bool{}
	err := filepath.WalkDir(filepath.Join(triagePersonaDir, "skills"), func(path string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		raw, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		for _, m := range citedSectionRE.FindAllSubmatch(raw, -1) {
			for _, n := range m[1:] {
				if len(n) > 0 {
					cited[string(n)] = true
				}
			}
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(cited) == 0 {
		t.Fatal("no skill cites an instructions.md section; the pattern no longer matches the skills")
	}
	for n := range cited {
		headings, ok := triageCitedSections[n]
		if !ok {
			t.Errorf("a skill cites instructions.md §%s, which triageCitedSections doesn't pin: add the section's heading in both personas", n)
			continue
		}
		if !hasHeading(cluster, headings[0]) {
			t.Errorf("cluster instructions lack %q, which the skills cite as §%s", headings[0], n)
		}
		if !hasHeading(triage, headings[1]) {
			t.Errorf("triage instructions lack %q: the skills cite §%s for the cluster's %q", headings[1], n, headings[0])
		}
	}
}

var citedSectionRE = regexp.MustCompile("`instructions\\.md`\\s+§(\\d+)(?:\\s+and\\s+§(\\d+))?")

func hasHeading(text, heading string) bool {
	for _, line := range strings.Split(text, "\n") {
		if strings.TrimSpace(line) == heading {
			return true
		}
	}
	return false
}

// triageInFileReferences is each section reference inside the triage
// instructions, by the words around it, with the section it must name. A new
// reference needs a row here, so a renumbering can't leave one pointing off.
var triageInFileReferences = map[string]string{
	"three report parameters (§%s)":          "6",
	"retried once with an allowed one (§%s)": "2",
	"in the format of §%s for":               "8",
	"for the report kind §%s picks":          "6",
	"will not serve the target (§%s)":        "1",
	"name the skill they need (§%s)":         "8",
	"Which report format of §%s you write":   "8",
	"`To authorize:` wording (§%s)":          "8",
	"and open no Pull Request (§%s)":         "2",
	"`open_pull_request` says (§%s)":         "6",
	"`gitops` is `none`** (§%s)":             "6",
}

// The triage instructions read each optional report parameter with its own
// printenv (the worker sets only the parameters a task carries, and one
// printenv of several exits 1 when any is unset), and each section reference
// inside them names the section it means.
func TestTheTriageInstructionsReadEachParameterAndReferToTheirOwnSections(t *testing.T) {
	t.Parallel()
	text := load(t, triagePersonaDir).Instructions
	for _, env := range []string{"PROFILE_TASK_REPORT", "PROFILE_TASK_OPEN_PULL_REQUEST", "PROFILE_TASK_GITOPS"} {
		if !strings.Contains(text, "`printenv "+env+"`") {
			t.Errorf("instructions don't read %s with its own `printenv %s`", env, env)
		}
	}
	if regexp.MustCompile(`printenv PROFILE_TASK_(REPORT|OPEN_PULL_REQUEST|GITOPS) PROFILE_TASK_`).MatchString(text) {
		t.Error("instructions read two report parameters with one printenv, which exits 1 when either is unset")
	}
	for context, n := range triageInFileReferences {
		if want := fmt.Sprintf(context, n); !strings.Contains(text, want) {
			t.Errorf("instructions lack %q", want)
		}
	}
	if got, want := strings.Count(text, "§"), len(triageInFileReferences); got != want {
		t.Errorf("instructions hold %d section references, triageInFileReferences pins %d: pin each new one", got, want)
	}
}
