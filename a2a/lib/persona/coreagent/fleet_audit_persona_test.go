package coreagent_test

import (
	"bytes"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// The fleet-audit persona (#5623, fleetAuditPersonaDir): the parent of the install's fleet-wide
// audits. Its report scripts are in the worker image (/opt/kube-agents/scripts/fleet-audit,
// a2a/Dockerfile.worker), copied from their sources at build time, so the
// persona carries only text.

// fleetAuditVendored maps each vendored file of the persona's fleet-audit
// skill to the source it copies: its source with only
// fleetAuditReferenceEdits applied.
var fleetAuditVendored = map[string]string{
	"references/findings-document.md": "../../../../agents/platform/skills/fleet-audit/references/findings-document.md",
	// The onboarding stream's SOP (#5623): the parent's merge, ranking and document steps.
	"references/onboarding-audit.md": "../../../../agents/platform/governance/onboarding_audit_sop.md",
}

// fleetAuditReferenceEdits is every way a vendored reference may differ from
// its source, as {old, new, occurrences in the source}: the platform agent's
// path to its own skill, and links to references the persona doesn't carry.
var fleetAuditReferenceEdits = map[string][]tseSkillEdit{
	"references/findings-document.md": {
		{"(`/opt/data/profiles/platform/skills/fleet-audit/SKILL.md`)", "(`/var/lib/agent-persona/skills/fleet-audit/SKILL.md`)", 1},
		{"collector stream ([finish.md](finish.md#step-3--finish))", "collector stream (one that takes a collector manifest)", 1},
		{"(see [The clean run](clean-run.md#the-clean-run))", "(the platform skill's clean-run reference)", 1},
		{"see the answers list under [Remediation pull requests](remediation.md#remediation-pull-requests).", "see the platform skill's remediation reference.", 1},
		// The profile parent writes no part of the document but each finding's
		// recommendation and remediation, through fill (#9572).
		{"which says when to open this file.\n", "which says when to open this file.\n\n" + fleetAuditAssembledNote + "\n", 1},
	},
}

// fleetAuditAssembledNote is the line the persona's copy of the findings
// document reference adds: on the profile route, assemble writes the document.
const fleetAuditAssembledNote = "`audit_report.py assemble` writes the document's scope, findings and `checks_run` from the children's records; you write only each finding's `recommendation` and `remediation`, through `fill`. The rules below say what those fields hold and what the scripts refuse, for when a refusal names one."

// The persona loads and renders for core-agent, with its
// one skill, no MCP server, and one optional parameter, dry_run, a name the
// gateway accepts (lib.TaskParameterNameRE): it runs fleet-wide, so a task
// names no target.
func TestTheFleetAuditPersonaRendersWhole(t *testing.T) {
	p := load(t, fleetAuditPersonaDir)
	grantsExactly(t, renderShipped(t, p), persona.ToolReadFile, persona.ToolShell)
	var skills []string
	for _, s := range p.Skills {
		skills = append(skills, s.Name)
	}
	if want := []string{"fleet-audit"}; !slices.Equal(skills, want) {
		t.Errorf("skills = %v, want %v", skills, want)
	}
	// dry_run marks a shadow run; report_only a live built-in row's report-only finish (#11071).
	if len(p.Manifest.Parameters) != 2 || p.Manifest.Parameters[0].Name != "dry_run" || p.Manifest.Parameters[0].Required ||
		p.Manifest.Parameters[1].Name != "report_only" || p.Manifest.Parameters[1].Required {
		t.Errorf("parameters = %+v, want dry_run and report_only, neither required", p.Manifest.Parameters)
	}
	for _, prm := range p.Manifest.Parameters {
		if !lib.TaskParameterNameRE.MatchString(prm.Name) {
			t.Errorf("parameter %q isn't a name the gateway accepts", prm.Name)
		}
	}
	if len(p.MCP.Servers) != 0 {
		t.Errorf("MCP servers = %v, want none", p.MCP.Servers)
	}
}

// No persona text points at the platform agent's home, its board or its
// Hermes settings, none of which a profile worker has.
func TestTheFleetAuditPersonaNamesNoBoardOrPlatformHome(t *testing.T) {
	p := load(t, fleetAuditPersonaDir)
	texts := map[string]string{persona.InstructionsFile: p.Instructions}
	for _, s := range p.Skills {
		for _, f := range s.Files {
			if persona.IsMarkdown(f.Path) {
				texts[path.Join(persona.SkillsDir, s.Name, f.Path)] = string(f.Data)
			}
		}
	}
	for name, text := range texts {
		for _, banned := range []string{"get-credentials", "kanban_", "/opt/data", "skill_view", "$HERMES_", "SETTINGS.md", "mcp-", "USER.md", "cluster_preflight"} {
			if strings.Contains(text, banned) {
				t.Errorf("%s still says %q", name, banned)
			}
		}
	}
}

// Every vendored file is its source with only its listed edits. A change to the platform agent's copy reaches the
// persona or fails here.
func TestTheFleetAuditPersonaVendoredFilesMatchTheirSources(t *testing.T) {
	skill := path.Join(fleetAuditPersonaDir, persona.SkillsDir, "fleet-audit")
	for rel, srcPath := range fleetAuditVendored {
		src, err := os.ReadFile(srcPath)
		if err != nil {
			t.Fatal(err)
		}
		dst, err := os.ReadFile(path.Join(skill, rel))
		if err != nil {
			t.Errorf("%s: %v (copy %s there)", rel, err, srcPath)
			continue
		}
		want := string(src)
		for _, ed := range fleetAuditReferenceEdits[rel] {
			if c := strings.Count(want, ed.old); c != ed.n {
				t.Errorf("%s: the edit of %q expects %d occurrences in the source, found %d", rel, ed.old, ed.n, c)
			}
			want = strings.ReplaceAll(want, ed.old, ed.new)
		}
		if !bytes.Equal([]byte(want), dst) {
			t.Errorf("%s differs from %s beyond its listed edits; copy the source over it", rel, srcPath)
		}
	}
}

// The skill carries nothing but its own SKILL.md and the vendored files, so
// nothing in it is unpinned.
func TestTheFleetAuditPersonaSkillHoldsOnlyPinnedFiles(t *testing.T) {
	root := path.Join(fleetAuditPersonaDir, persona.SkillsDir, "fleet-audit")
	err := filepath.WalkDir(root, func(full string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		rel, err := filepath.Rel(root, full)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if _, ok := fleetAuditVendored[rel]; !ok && rel != persona.SkillFile {
			t.Errorf("skills/fleet-audit/%s is neither the skill's SKILL.md nor a vendored file in fleetAuditVendored", rel)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
}

// Every file the persona's rendered text points at resolves where a profile
// worker reads it (#8843): a parent whose first read failed on a relative
// link left its prompt's steps and never delegated. The rule is
// assertPersonaFileReferencesResolve, shared with the cluster persona.
func TestTheFleetAuditPersonasFileReferencesResolveOnTheWorker(t *testing.T) {
	assertPersonaFileReferencesResolve(t, fleetAuditPersonaDir)
}

// The parent delegates before it reads (#8843, #7966): a parent that opened
// the findings reference or read files first explored for minutes and never
// delegated, with no failed read before it. So the instructions put the step
// right before the delegate step, and the skill says its reference is for
// after the results are in.
func TestTheFleetAuditPersonaDelegatesBeforeItReads(t *testing.T) {
	instructions, err := os.ReadFile(filepath.Join(fleetAuditPersonaDir, "instructions.md"))
	if err != nil {
		t.Fatal(err)
	}
	// The numbered steps, by their opening words: the delegate-first step is
	// the one right before the step that sends the batch.
	var steps []string
	for _, line := range strings.Split(string(instructions), "\n") {
		if m := regexp.MustCompile(`^\d+\. (.*)$`).FindStringSubmatch(line); m != nil {
			steps = append(steps, m[1])
		}
	}
	at := -1
	for i, step := range steps {
		if strings.HasPrefix(step, "Delegate before you read.") {
			at = i
		}
	}
	if at < 0 || at+1 >= len(steps) || !strings.HasPrefix(steps[at+1], "Delegate one `cluster` task") {
		t.Fatalf("the instructions don't put \"Delegate before you read\" as the step right before the delegate step: %q", steps)
	}
	step := steps[at]
	// It keeps the skill's own body open (start's command is in SKILL.md),
	// holds the ban until the last batch, and lets an empty scope finish.
	for _, part := range []string{"Load the `fleet-audit` skill and run its `start`", "these instructions or your task's request", "until every batch's results are in", "With no cluster in scope there is nothing to wait for"} {
		if !strings.Contains(step, part) {
			t.Errorf("the delegate-first step doesn't say %q", part)
		}
	}
	skill, err := os.ReadFile(filepath.Join(fleetAuditPersonaDir, "skills", "fleet-audit", "SKILL.md"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(skill), "You don't need it before you delegate, so don't open it before then.") {
		t.Errorf("the skill doesn't say its findings reference is for after the children's results")
	}
}

// The parent builds its document on the record route (#9572): `assemble` from the children's
// saved results, each bound to the cluster it delegated (or from a collector manifest), `fill`
// once per finding, and `finish --assembled`, on one absolute findings path. A parent that
// typed the document, or a block of its findings, into one tool call was cut short by the
// model's output limit and stored nothing (#9466); a relative `findings.json` could name a
// different file from one call to the next.
func TestTheFleetAuditPersonaBuildsItsDocumentByAssembleAndFill(t *testing.T) {
	skill, err := os.ReadFile(filepath.Join(fleetAuditPersonaDir, "skills", "fleet-audit", "SKILL.md"))
	if err != nil {
		t.Fatal(err)
	}
	instructions, err := os.ReadFile(filepath.Join(fleetAuditPersonaDir, "instructions.md"))
	if err != nil {
		t.Fatal(err)
	}
	for _, part := range []string{
		"/tmp/findings-<audit id>.json",
		"pass that same path to all three steps",
		"--record-file <project>/<location>/<cluster>=<saved path>",
		"`Saved verbatim to <path>`",
		"with nothing after the `=`",
		"assemble --audit <audit id> --out <path> --manifest-file <manifest path>",
		"never run `assemble` again to get round a refusal",
		"`--listing-unavailable <project id>` for each project the delegate tool names among the \"Projects in scope whose clusters are listed elsewhere\"",
		"fill --audit <audit id> --findings-file <path> --finding <id>",
		"one call per finding",
		"finish --audit <audit id> --findings-file <path> --assembled --store-only",
		"never pass a child's text, or a block of findings, through a tool call yourself",
	} {
		if !strings.Contains(string(skill), part) {
			t.Errorf("the skill doesn't say %q", part)
		}
	}
	for _, stale := range []string{"findings.json", "12,000 characters", "Write `findings.json`"} {
		if strings.Contains(string(skill), stale) || strings.Contains(string(instructions), stale) {
			t.Errorf("the persona still says %q", stale)
		}
	}
	for _, part := range []string{"`assemble` once, `fill` once per finding it lists, then `finish --assembled`", "give its cluster to `assemble` all the same", "End the run only after `finish` succeeds (exit status 0)", "end with a reply that says the run stored no report and why"} {
		if !strings.Contains(string(instructions), part) {
			t.Errorf("the instructions don't say %q", part)
		}
	}
}

// A request that gives no cluster task's text (a direct submission, onboarding's
// first inventory) still gets records: the persona has the parent end each
// cluster task's text with the item route's record steps, and adds nothing when
// the request gives that text (the canaries; the operator's
// TestEveryFleetAuditCanaryGivesEachClusterTasksText), so a child never gets
// two routes.
func TestTheFleetAuditPersonaGivesChildrenTheRecordStepsOnlyWhenTheRequestDoesNot(t *testing.T) {
	instructions, err := os.ReadFile(filepath.Join(fleetAuditPersonaDir, "instructions.md"))
	if err != nil {
		t.Fatal(err)
	}
	for _, part := range []string{
		"If your task's request says what each cluster task's text is, send exactly that and add nothing.",
		"Otherwise end each cluster task's text with its record steps",
		"`python3 /opt/kube-agents/scripts/fleet-audit/audit_report.py record --audit <audit id> --file /tmp/fleet-audit-record.json`",
		"first `--scope`",
		"then `--finding` once per problem",
		"`--seal` as its only other flag",
		"start your reply with the one line it prints",
	} {
		if !strings.Contains(string(instructions), part) {
			t.Errorf("the instructions don't say %q", part)
		}
	}
}
