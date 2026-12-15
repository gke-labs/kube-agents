package memory

import (
	"fmt"
	"io/fs"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strings"
)

// A plan is a project-repository record at knowledge/plan/PLN-YYYY-NNN.md: an
// intent, the sources it was written from, and up to planMaxPhases phases,
// each with a person's approval and a gate of items the weekly review can
// read. A person changes it only by merging an edit, and nothing the planner
// runs writes it. It is accepted in a project repository alone, is never
// loaded from a managed or context repository, and reaches the project store
// only (indexProjectRepo).
//
// Its phases and intent are decoded loosely (any) and checked here by type,
// rather than by the decoder, so the curator and decision_memory.py validate
// refuse the same files with a reason rather than one of them failing to
// parse. tests/data/plan_records.json holds both to the same rows.

const (
	RecordTypePlan RecordType = "plan"

	// StatusDone and StatusAbandoned are plan statuses only.
	StatusDone      RecordStatus = "done"
	StatusAbandoned RecordStatus = "abandoned"

	PlanGatePRMerged     = "pr-merged"
	PlanGateIssueClosed  = "issue-closed"
	PlanGateRecordActive = "record-active"
	PlanGateQuietFor     = "quiet-for"

	planMaxPhases    = 6
	planMaxGateItems = 8
	planMaxQuietDays = 365
)

// The sequence takes three to six digits, so an id stays short enough for
// every digest line that names it.
var rePlanID = regexp.MustCompile(`^PLN-[0-9]{4}-[0-9]{3,6}$`)

// planPhaseKeys and planGateKeys are the only keys a phase and a gate item may
// carry, so a misspelt key is refused rather than read as absent.
var (
	planPhaseKeys = map[string]bool{"name": true, "approved": true, "gate": true}
	planGateKeys  = map[string]bool{"kind": true, "ref": true, "days": true, "cites": true}
)

// isRecordOrPlanID reports whether id is a well-formed decision, lesson or
// plan id.
func isRecordOrPlanID(id string) bool {
	return reRecordID.MatchString(id) || rePlanID.MatchString(id)
}

// validatePlan is ValidateRecord for a plan.
func validatePlan(r Record) []string {
	var errs []string
	if !rePlanID.MatchString(r.Meta.ID) {
		errs = append(errs, fmt.Sprintf("id %q must match PLN-YYYY-NNN, with 3 to 6 digits after the year", r.Meta.ID))
	}
	switch r.Meta.Status {
	case StatusProposed, StatusActive, StatusDone, StatusAbandoned:
	default:
		errs = append(errs, fmt.Sprintf("invalid plan status %q", r.Meta.Status))
	}
	if strings.TrimSpace(r.Meta.Title) == "" {
		errs = append(errs, "title is required")
	}
	if intent, ok := r.Meta.Intent.(string); !ok || strings.TrimSpace(intent) == "" {
		errs = append(errs, "intent is required text")
	}
	if !r.IsProject() {
		errs = append(errs, "a plan belongs in a project repository")
	} else if why := SourcesRefusal(r.Meta.Sources); why != "" {
		errs = append(errs, "sources: "+why)
	}
	phases, ok := r.Meta.Phases.([]any)
	if !ok || len(phases) == 0 || len(phases) > planMaxPhases {
		return append(errs, fmt.Sprintf("phases must be a list of 1 to %d phases", planMaxPhases))
	}
	names := map[string]bool{}
	var approved []bool
	for i, raw := range phases {
		at := fmt.Sprintf("phases[%d]", i)
		phase, ok := raw.(map[string]any)
		if !ok {
			errs = append(errs, at+" must be a mapping")
			continue
		}
		errs = append(errs, unknownPlanKeys(at, phase, planPhaseKeys)...)
		name, _ := phase["name"].(string)
		name = strings.TrimSpace(name)
		switch {
		case name == "":
			errs = append(errs, at+".name is required text")
		case names[name]:
			errs = append(errs, fmt.Sprintf("%s.name %q repeats an earlier phase", at, name))
		}
		names[name] = true
		ok, isBool := phase["approved"].(bool)
		if !isBool {
			errs = append(errs, at+".approved must be true or false")
		}
		approved = append(approved, ok)
		gate, isList := phase["gate"].([]any)
		if !isList || len(gate) == 0 || len(gate) > planMaxGateItems {
			errs = append(errs, fmt.Sprintf("%s.gate must be a list of 1 to %d items", at, planMaxGateItems))
			continue
		}
		for j, item := range gate {
			errs = append(errs, planGateRefusals(fmt.Sprintf("%s.gate[%d]", at, j), item)...)
		}
	}
	for i := 1; i < len(approved); i++ {
		if approved[i] && !approved[i-1] {
			errs = append(errs, fmt.Sprintf("phases[%d] is approved after an unapproved phase", i))
			break
		}
	}
	if (r.Meta.Status == StatusActive || r.Meta.Status == StatusDone) && len(approved) > 0 && !approved[0] {
		errs = append(errs, "an active or done plan needs its first phase approved")
	}
	return errs
}

// planGateRefusals checks one gate item: a kind from the closed set, and only
// the keys that kind reads.
func planGateRefusals(at string, raw any) []string {
	item, ok := raw.(map[string]any)
	if !ok {
		return []string{at + " must be a mapping"}
	}
	errs := unknownPlanKeys(at, item, planGateKeys)
	kind, _ := item["kind"].(string)
	kind = strings.TrimSpace(kind)
	refText := func(key string) (string, bool) {
		v, ok := item[key].(string)
		return strings.TrimSpace(v), ok
	}
	only := func(keys ...string) {
		for key := range planGateKeys {
			if _, present := item[key]; present && key != "kind" && !slices.Contains(keys, key) {
				errs = append(errs, fmt.Sprintf("%s.%s is not read by %s", at, key, kind))
			}
		}
	}
	switch kind {
	case PlanGatePRMerged, PlanGateIssueClosed:
		only("ref")
		if ref, _ := refText("ref"); !reSourceForgeRef.MatchString(ref) {
			errs = append(errs, at+".ref must be owner/repo#N")
		}
	case PlanGateRecordActive:
		only("ref")
		if ref, _ := refText("ref"); !reRecordID.MatchString(ref) {
			errs = append(errs, at+".ref must be a DEC- or LES- record id")
		}
	case PlanGateQuietFor:
		only("days", "cites")
		if !planWholeNumberIn(item["days"], 1, planMaxQuietDays) {
			errs = append(errs, fmt.Sprintf("%s.days must be a whole number from 1 to %d", at, planMaxQuietDays))
		}
		if cites, _ := refText("cites"); !reSourceForgeRef.MatchString(cites) {
			errs = append(errs, at+".cites must be owner/repo#N")
		}
	default:
		errs = append(errs, fmt.Sprintf("%s.kind must be one of %s, %s, %s, %s", at,
			PlanGatePRMerged, PlanGateIssueClosed, PlanGateRecordActive, PlanGateQuietFor))
	}
	sort.Strings(errs)
	return errs
}

// planWholeNumberIn reports whether v is a number with no fraction in [lo, hi].
// The decoder gives every number as a float64.
func planWholeNumberIn(v any, lo, hi int) bool {
	n, ok := v.(float64)
	return ok && n == math.Trunc(n) && n >= float64(lo) && n <= float64(hi)
}

func unknownPlanKeys(at string, m map[string]any, allowed map[string]bool) []string {
	var errs []string
	for key := range m {
		if !allowed[key] {
			errs = append(errs, fmt.Sprintf("%s.%s is not a %s key", at, key, planKeyNoun(allowed)))
		}
	}
	sort.Strings(errs)
	return errs
}

func planKeyNoun(allowed map[string]bool) string {
	if allowed["gate"] {
		return "phase"
	}
	return "gate item"
}

// planIndexLines renders a plan's intent and phases for the index, so a
// recalled plan carries its goal, what is approved and each gate. A value
// of the wrong shape is left out; only a valid plan is indexed.
// decision_memory.py's render_for_index writes the same lines.
func planIndexLines(m RecordMeta) []string {
	var lines []string
	if intent, ok := m.Intent.(string); ok && strings.TrimSpace(intent) != "" {
		lines = append(lines, "Intent: "+strings.TrimSpace(intent))
	}
	phases, _ := m.Phases.([]any)
	for i, p := range phases {
		phase, ok := p.(map[string]any)
		if !ok {
			continue
		}
		name, _ := phase["name"].(string)
		state := "not approved"
		if ok, _ := phase["approved"].(bool); ok {
			state = "approved"
		}
		var gates []string
		items, _ := phase["gate"].([]any)
		for _, it := range items {
			item, ok := it.(map[string]any)
			if !ok {
				continue
			}
			kind, _ := item["kind"].(string)
			kind = strings.TrimSpace(kind)
			if kind == PlanGateQuietFor {
				days, _ := item["days"].(float64)
				cites, _ := item["cites"].(string)
				gates = append(gates, fmt.Sprintf("%s %g days, cites %s", kind, days, strings.TrimSpace(cites)))
				continue
			}
			ref, _ := item["ref"].(string)
			gates = append(gates, kind+" "+strings.TrimSpace(ref))
		}
		lines = append(lines, fmt.Sprintf("Phase %d, %s (%s): %s", i+1, strings.TrimSpace(name), state, strings.Join(gates, "; ")))
	}
	return lines
}

// planRecordDirs gives <root>/plan and <root>/plans for each knowledge
// root, with a trailing decision or lesson leaf dropped, cleaned and each
// once. A directory with a segment starting with a dot is left out: the
// verified snapshot keeps its own layout (.repos, .staging) under such
// names. tests/data/plan_record_dirs.json pins it for validate too.
func planRecordDirs(roots []string) []string {
	var subDirs []string
	seenSub := map[string]bool{}
	for _, root := range roots {
		base := stripKnowledgeLeaf(root)
		for _, leaf := range []string{"plan", "plans"} {
			if sub := filepath.ToSlash(filepath.Join(base, leaf)); !seenSub[sub] && !hasDotSegment(sub) {
				seenSub[sub] = true
				subDirs = append(subDirs, sub)
			}
		}
	}
	return subDirs
}

// LoadPlanRecords reads the plan files of a repository: every *.md under
// <root>/plan and <root>/plans for each knowledge root intent.yaml names
// (knowledge by default). It returns the files that parse as records, and
// how many didn't. A parsed file whose type isn't plan is returned as it is;
// the caller refuses it, since only plans are read from these directories.
func LoadPlanRecords(repoDir string) ([]Record, int, error) {
	repoRoot, err := os.OpenRoot(repoDir)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, 0, nil
		}
		return nil, 0, err
	}
	defer repoRoot.Close()
	subDirs := planRecordDirs(intentRoots(repoDir))
	var out []Record
	unparsed := 0
	for _, sub := range subDirs {
		entries, err := fs.ReadDir(repoRoot.FS(), sub)
		if err != nil {
			continue
		}
		for _, e := range entries {
			if e.IsDir() || !strings.HasSuffix(e.Name(), ".md") || isSkippedRootKnowledgeFile(strings.ToLower(e.Name())) {
				continue
			}
			rel := filepath.ToSlash(filepath.Join(sub, e.Name()))
			raw, err := readBoundedFromRoot(repoRoot, filepath.FromSlash(rel))
			if err != nil {
				return nil, 0, err
			}
			rec, err := ParseRecord(string(raw), rel)
			if err != nil {
				unparsed++
				continue
			}
			out = append(out, rec)
		}
	}
	// By path, so which of two files with one id comes first is fixed.
	sort.Slice(out, func(i, j int) bool { return out[i].Path < out[j].Path })
	return out, unparsed, nil
}
