package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A script child (#8282) is a child task that runs one script from its own
// profile's spec.scripts. Only a script run asks for one (a delegate entry
// naming `script`, with no text), the child's card has to name the script,
// and the gateway mints the script into that child's grant and authority
// block alone. These cases drive it through the trigger ingress, as a
// schedule's script run does.

// scriptChildScript is the scripts the script-child cards name.
const (
	scriptChildStallScan   = "stall-scan"
	scriptChildDriftRecord = "drift-record"
	scriptRunScript        = "compliance-audit"
	scriptRunKey           = "trigger:schedule/kubeagents-system/compliance-audit"
)

// scriptChildCards are the trigger rig's cards plus: helpers, scriptsOnly at
// read and unattended, naming two scripts and delegating; scanner, which
// takes both a script child and a model child; and quiet, naming a script
// but not listing unattended, which a scheduled run's child needs.
func scriptChildCards() []*lib.AgentCard {
	return []*lib.AgentCard{
		{Name: "helpers", Tiers: []string{"read", "unattended"}, Parameters: clusterParams, ScriptsOnly: true, Delegates: true,
			Scripts: []string{scriptChildStallScan, scriptChildDriftRecord}},
		{Name: "scanner", Tiers: []string{"read", "unattended"}, Parameters: clusterParams, Scripts: []string{scriptChildStallScan}},
		{Name: "quiet", Tiers: []string{"read"}, Parameters: clusterParams, Scripts: []string{scriptChildStallScan}},
	}
}

// startScriptRun submits a schedule's run of profile naming script ("" for a
// prompt run) with params as its target, and returns the run's submission and
// its executor, working.
func startScriptRun(t *testing.T, tr *triggerRig, profile, script string, params map[string]string) (lib.Envelope, *lib.TaskExecution) {
	t.Helper()
	return startScriptRunWith(t, tr, scriptChildCards(), profile, script, params)
}

// startScriptRunWith is startScriptRun with cards put in place of
// scriptChildCards.
func startScriptRunWith(t *testing.T, tr *triggerRig, cards []*lib.AgentCard, profile, script string, params map[string]string) (lib.Envelope, *lib.TaskExecution) {
	t.Helper()
	for _, c := range cards {
		tr.g.profiles.put(c.Name, c)
	}
	s := goodScheduleSubmit()
	s.Profile, s.Trigger.Script, s.Parameters = profile, script, params
	if reply := tr.submit(t, "schedule", s); reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var origin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
		t.Fatal(err)
	}
	parent := tr.execFor(t, &origin, profile)
	if err := parent.PublishStatus(context.Background(), lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	return origin, parent
}

// scriptChild is one child submission: its profile, tier, the script its
// grant binds and the one its authority block claims.
type scriptChild struct {
	profile, tier, grant, block string
	env                         *lib.Envelope
}

func (c scriptChild) String() string {
	return fmt.Sprintf("%s/%s/grant=%s/block=%s", c.profile, c.tier, c.grant, c.block)
}

// scriptChildren is every child submission so far, sorted.
func scriptChildren(t *testing.T, tr *triggerRig) []scriptChild {
	t.Helper()
	var out []scriptChild
	for _, m := range tr.submissions() {
		profile, tier, kind, _, ok := lib.ParseSubmitSubject(m.Subject)
		if !ok || kind != lib.SubmitKindChild {
			continue
		}
		env := &lib.Envelope{}
		if err := json.Unmarshal(m.Data, env); err != nil {
			t.Fatal(err)
		}
		block, err := capability.ChildScriptFromAuthority(env.Authority)
		if err != nil {
			t.Fatalf("the child's block: %v", err)
		}
		if trig, err := capability.TriggerFromAuthority(env.Authority); err != nil || trig != nil {
			t.Fatalf("a child's block claims trigger %+v, %v", trig, err)
		}
		out = append(out, scriptChild{profile: profile, tier: tier, grant: grantOf(t, tr.rig, env).ChildScript, block: block, env: env})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].String() < out[j].String() })
	return out
}

// delegateOutcome publishes artifact from parent and waits for the
// delegation to settle: want children minted, or (want 0) an end on the
// parent's record and a refusal on its .in. With want 0 a minted child also
// ends the wait, so a check that lets one through fails naming it instead of
// on the deadline. It returns the children, the record's end and the
// refusals' texts.
func delegateOutcome(t *testing.T, tr *triggerRig, parent *lib.TaskExecution, profile, taskID string, artifact lib.Artifact, want int) ([]scriptChild, string, string) {
	t.Helper()
	ctx := context.Background()
	if err := parent.PublishArtifact(ctx, artifact); err != nil {
		t.Fatal(err)
	}
	var end string
	waitFor(t, "the delegation to settle", func() bool {
		rec, _ := tr.g.reg.Get(ctx, scriptRunKey)
		if rec == nil {
			return false
		}
		end = rec.delegationEndFor(taskID)
		if want == 0 {
			if len(scriptChildrenNow(tr)) > 0 {
				return true
			}
			return end != "" && len(refusalsOn(t, tr.rig, profile, taskID)) > 0
		}
		return len(childrenOf(rec, taskID)) == want && len(scriptChildrenNow(tr)) == want
	})
	time.Sleep(200 * time.Millisecond)
	var refusals []string
	for _, r := range refusalsOn(t, tr.rig, profile, taskID) {
		refusals = append(refusals, r.Text)
	}
	return scriptChildren(t, tr), end, strings.Join(refusals, "\n")
}

// scriptChildrenNow counts child submissions without decoding them.
func scriptChildrenNow(tr *triggerRig) []string {
	var out []string
	for _, m := range tr.submissions() {
		if _, _, kind, _, ok := lib.ParseSubmitSubject(m.Subject); ok && kind == lib.SubmitKindChild {
			out = append(out, m.Subject)
		}
	}
	return out
}

func scriptEntry(addressee, script, project, location, cluster string) lib.DelegateTask {
	return lib.DelegateTask{Addressee: addressee, Script: script, Parameters: targetParams(project, location, cluster)}
}

// A script run's script child is minted at read on its profile's child
// intake, its grant binding the entry's script and its block claiming the
// same, with no trigger: as a single request, and as a batch of one, which
// is the single shape.
func TestAScriptRunsScriptChildCarriesItsScriptOnGrantAndBlock(t *testing.T) {
	t.Parallel()
	for name, artifact := range map[string]func(*testing.T) lib.Artifact{
		"single": func(t *testing.T) lib.Artifact {
			return rawDelegateArtifact(t, map[string]any{"addressee": "helpers", "script": scriptChildStallScan,
				"parameters": targetParams("p1", "us-east1", "prod")})
		},
		"a batch of one": func(t *testing.T) lib.Artifact {
			return delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod"))
		},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, nil)
			origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
			children, _, _ := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID, artifact(t), 1)
			want := "helpers/read/grant=stall-scan/block=stall-scan"
			if len(children) != 1 || children[0].String() != want {
				t.Fatalf("children %v, want [%s]", children, want)
			}
			parts := messageParts(t, children[0].env)
			for _, p := range parts {
				if p.Kind == "text" && p.Text != "" {
					t.Errorf("a script child's submission carries text %q", p.Text)
				}
			}
		})
	}
}

// Each child of a batch carries its own entry's script, and a model child in
// the same batch carries none: the block a batch shares is not where a
// script comes from.
func TestABatchMixingScriptAndModelChildrenGivesEachItsOwn(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, func(c *Config) { c.DelegationWidthMax = 4 })
	origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
	artifact := delegateBatchArtifact(t,
		scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod"),
		scriptEntry("helpers", scriptChildDriftRecord, "p1", "us-east1", "dev"),
		lib.DelegateTask{Addressee: "cluster", Text: "read it", Parameters: targetParams("p1", "us-central1", "prod")},
		scriptEntry("scanner", scriptChildStallScan, "p1", "us-east1", "qa"),
	)
	children, _, _ := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID, artifact, 4)
	var got []string
	for _, c := range children {
		got = append(got, c.String())
	}
	want := []string{
		"cluster/read/grant=/block=",
		"helpers/read/grant=drift-record/block=drift-record",
		"helpers/read/grant=stall-scan/block=stall-scan",
		"scanner/read/grant=stall-scan/block=stall-scan",
	}
	if !slices.Equal(got, want) {
		t.Fatalf("children %v, want %v", got, want)
	}
}

// What a script run's script entry, or a script entry from a prompt run, is
// refused under: nothing is minted, the record ends the request, and the
// parent hears the notice.
func TestAScriptChildIsRefusedUnlessEveryCheckHolds(t *testing.T) {
	t.Parallel()
	in := func(project, location, cluster string) map[string]string {
		return targetParams(project, location, cluster)
	}
	for _, tc := range []struct {
		name string
		// profile and script are the run's; params its target.
		profile, script string
		params          map[string]string
		artifact        func(*testing.T) lib.Artifact
		notice          string
	}{
		{name: "a script entry with text is malformed",
			artifact: func(t *testing.T) lib.Artifact {
				return rawDelegateArtifact(t, map[string]any{"addressee": "helpers", "script": scriptChildStallScan, "text": "run it",
					"parameters": in("p1", "us-east1", "prod")})
			},
			notice: whyRequestMalformed},
		{name: "a batch entry with text and a script is malformed",
			artifact: func(t *testing.T) lib.Artifact {
				e := scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod")
				e.Text = "run it"
				return delegateBatchArtifact(t, e, scriptEntry("helpers", scriptChildDriftRecord, "p1", "us-east1", "dev"))
			},
			notice: whyRequestMalformed},
		{name: "a script the card doesn't name is refused",
			artifact: func(t *testing.T) lib.Artifact {
				return delegateBatchArtifact(t, scriptEntry("helpers", "rm-everything", "p1", "us-east1", "prod"))
			},
			notice: fmt.Sprintf(noticeUnknownScript, "helpers", "rm-everything")},
		{name: "a card that names no scripts takes no script child",
			artifact: func(t *testing.T) lib.Artifact {
				return delegateBatchArtifact(t, scriptEntry("cluster", scriptChildStallScan, "p1", "us-east1", "prod"))
			},
			notice: fmt.Sprintf(noticeUnknownScript, "cluster", scriptChildStallScan)},
		{name: "one unknown script refuses the whole batch",
			artifact: func(t *testing.T) lib.Artifact {
				return delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod"),
					scriptEntry("helpers", "rm-everything", "p1", "us-east1", "dev"))
			},
			notice: fmt.Sprintf(noticeUnknownScript, "helpers", "rm-everything")},
		{name: "a prompt entry to a scriptsOnly profile is refused",
			artifact: func(t *testing.T) lib.Artifact {
				return delegateBatchArtifact(t, lib.DelegateTask{Addressee: "helpers", Text: "look", Parameters: in("p1", "us-east1", "prod")})
			},
			notice: fmt.Sprintf(noticeProfileScriptsOnly, "helpers")},
		{name: "a script child outside the install's scope is refused",
			artifact: func(t *testing.T) lib.Artifact {
				return delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, "p2", "us-east1", "prod"))
			},
			notice: "p2"},
		{name: "a script child outside a cluster-scoped run's own cluster is refused",
			profile: "scoped-audit", params: in("p1", "us-east1", "prod"),
			artifact: func(t *testing.T) lib.Artifact {
				return delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "dev"))
			},
			notice: fmt.Sprintf(noticeOutsideParentScope, "cluster p1/us-east1/dev", "cluster p1/us-east1/prod")},
		{name: "a script child to a profile that takes no scheduled work is refused",
			artifact: func(t *testing.T) lib.Artifact {
				return delegateBatchArtifact(t, scriptEntry("quiet", scriptChildStallScan, "p1", "us-east1", "prod"))
			},
			notice: fmt.Sprintf(noticeUnattendedChild, "quiet")},
		{name: "a script child to platform is refused",
			artifact: func(t *testing.T) lib.Artifact {
				return rawDelegateArtifact(t, map[string]any{"addressee": targetPlatform, "script": scriptChildStallScan})
			},
			notice: noticeProfileParentToPlatform},
		{name: "a prompt run asks for no script child", script: "-",
			artifact: func(t *testing.T) lib.Artifact {
				return delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod"))
			},
			notice: noticeScriptChildParent},
		{name: "a prompt run asks for no script child of a profile that takes both", script: "-",
			artifact: func(t *testing.T) lib.Artifact {
				return delegateBatchArtifact(t, scriptEntry("scanner", scriptChildStallScan, "p1", "us-east1", "prod"))
			},
			notice: noticeScriptChildParent},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			tr := startTriggerRig(t, func(c *Config) { c.DelegationWidthMax = 4 })
			tr.g.profiles.put("scoped-audit", &lib.AgentCard{Name: "scoped-audit", Tiers: []string{"read", "unattended"}, Delegates: true,
				Parameters: clusterParams})
			profile, script := tc.profile, tc.script
			if profile == "" {
				profile = "fleet-audit"
			}
			switch script {
			case "":
				script = scriptRunScript
			case "-":
				script = ""
			}
			origin, parent := startScriptRun(t, tr, profile, script, tc.params)
			children, end, refusals := delegateOutcome(t, tr, parent, profile, origin.TaskID, tc.artifact(t), 0)
			if len(children) != 0 {
				t.Fatalf("a refused request minted %v", children)
			}
			if !strings.Contains(end, tc.notice) || !strings.Contains(refusals, tc.notice) {
				t.Fatalf("the delegation ended %q, told the parent %q; want both naming %q", end, refusals, tc.notice)
			}
		})
	}
}

// A script child's own delegation is a child's, not a script run's. While
// the script child runs, its delegation is refused as busy (one live child a
// conversation), so this drives the two steps behind it on the child's own
// record: its prompt entry's route carries no script and its script entry is
// refused (delegateEntryCheck), and a child minted with a block that names a
// script (as a batch's shared one might) gets none on its block or grant
// unless its own route carries one (startTaskWith, mintTaskCapability). A
// child root never inherits its parent's script.
func TestAScriptChildsOwnChildCarriesNoScript(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
	children, _, _ := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID,
		delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod")), 1)
	if len(children) != 1 || children[0].grant != scriptChildStallScan {
		t.Fatalf("the script child: %v", children)
	}
	childID := children[0].env.TaskID
	ctx := context.Background()
	l := tr.g.lockSession(scriptRunKey)
	l.Lock()
	defer l.Unlock()
	rec, err := tr.g.reg.Get(ctx, scriptRunKey)
	if err != nil || rec == nil {
		t.Fatalf("the run's record: %v", err)
	}
	child, ok := rec.TaskRefFor(childID)
	if !ok || child.TriggerScript != "" {
		t.Fatalf("the script child's entry = %+v, want one that is no script run", child)
	}
	if _, no := tr.g.delegateEntryCheck(rec, child, true, scriptEntry("scanner", scriptChildStallScan, "p1", "us-east1", "prod"), true); no == nil || no.rule != ruleDelegationScriptParent {
		t.Fatalf("a script child's script entry: %+v, want refused under %s", no, ruleDelegationScriptParent)
	}
	route, no := tr.g.delegateEntryCheck(rec, child, true, lib.DelegateTask{Addressee: "cluster", Text: "look", Parameters: targetParams("p1", "us-east1", "prod")}, true)
	if no != nil || route == nil || route.ChildScript != "" {
		t.Fatalf("a script child's prompt entry: route %+v, refusal %+v; want a route with no script", route, no)
	}
	authority, err := AuthorityFromAttribution(child.Attribution)
	if err != nil {
		t.Fatal(err)
	}
	authority.Via = &AuthorityVia{TaskID: childID, Session: child.Addressee, ProfileChain: child.ProfileChain, Scope: child.Scope}
	authority.ChildScript = scriptChildStallScan
	grandchildID, ok := tr.g.startTaskWith(ctx, rec, taskStart{Text: "look", Requester: *child.Requester, Authority: authority,
		CorrelationID: child.CorrelationID, Role: taskRoleChild, ParentTaskID: childID, Depth: child.Depth + 1, Route: route,
		ProfileChain: childProfileChain(child, true), Scheduled: true, RootTaskID: child.rootID(), Addressee: route.Profile, KeepActive: true})
	if !ok {
		t.Fatal("the grandchild wasn't started")
	}
	env := submissionFor(t, tr.rig, "cluster", grandchildID)
	if strings.Contains(string(env.Authority), `"childScript"`) {
		t.Fatalf("a script child's own child names a child script on its block: %s", env.Authority)
	}
	if got := grantOf(t, tr.rig, env).ChildScript; got != "" {
		t.Fatalf("a script child's own child's grant binds %q, want none", got)
	}
}

// A script entry from a session turn is refused: a session never asks for a
// script child, whatever profile it names.
func TestASessionTurnAsksForNoScriptChild(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawner(t)
	for _, c := range scriptChildCards() {
		r.g.profiles.put(c.Name, c)
	}
	conv := "discord:g1/t-script-child"
	exec, origin, _ := sessionTurn(t, r, spawn, conv, "x")
	if err := exec.PublishArtifact(context.Background(), rawDelegateArtifact(t, map[string]any{"addressee": "scanner", "script": scriptChildStallScan,
		"parameters": targetParams("p1", "us-east1", "prod")})); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "refusal line", loggedContaining(r, "delegation refused", "rule="+ruleDelegationScriptParent, origin.TaskID))
	if got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"scanner.>"); len(got) != 0 {
		t.Fatalf("a session's script entry submitted %d task(s)", len(got))
	}
}

// A profile task a person's turn started is no script run: its script entry
// is refused, and nothing is minted.
func TestAPromptProfileParentAsksForNoScriptChild(t *testing.T) {
	t.Parallel()
	r := startDelegateTargetsRig(t)
	for _, c := range scriptChildCards() {
		r.g.profiles.put(c.Name, c)
	}
	conv := "console:tab-script-child"
	origin := rootOn(t, r, conv, "chat")
	parent := r.execFor(t, origin, "chat")
	ctx := context.Background()
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := parent.PublishArtifact(ctx, rawDelegateArtifact(t, map[string]any{"addressee": "scanner", "script": scriptChildStallScan,
		"parameters": targetParams("p1", "us-east1", "prod")})); err != nil {
		t.Fatal(err)
	}
	rec := waitForRecord(t, r, conv, "the delegation's outcome", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(origin.TaskID)
		return ok && (len(ref.Children) > 0 || ref.DelegationEnd != "")
	})
	ref, _ := rec.TaskRefFor(origin.TaskID)
	if len(ref.Children) != 0 || !strings.Contains(ref.DelegationEnd, noticeScriptChildParent) {
		t.Fatalf("children %v, end %q; want none and an end naming %q", ref.Children, ref.DelegationEnd, noticeScriptChildParent)
	}
}

// A script run is told the gateway takes script children, and each target
// lists the scripts a script child to it is accepted with: a scriptsOnly
// profile for its scripts alone, marked so; a profile that takes both with
// its scripts; one naming none as it was. A profile whose scheduled-work
// check refuses it is listed for nothing. Every script listed is accepted
// when the run asks for it.
func TestAScriptRunsTargetsAdvertiseScriptChildren(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, func(c *Config) { c.DelegationWidthMax = 4 })
	origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
	got := targetsOn(t, &origin)
	if !got.ScriptChildren {
		t.Fatalf("a script run's targets don't advertise script children: %+v", got)
	}
	byName := map[string]lib.DelegateTarget{}
	for _, d := range got.Targets {
		byName[d.Name] = d
	}
	if names := targetNames(got); !slices.Equal(names, []string{"cluster", "fleet-audit", "helpers", "scanner"}) {
		t.Fatalf("a script run's targets = %v", names)
	}
	if h := byName["helpers"]; !h.ScriptsOnly || !slices.Equal(h.Scripts, []string{scriptChildStallScan, scriptChildDriftRecord}) {
		t.Errorf("helpers is listed as %+v, want scripts only with both its scripts", h)
	}
	if s := byName["scanner"]; s.ScriptsOnly || !slices.Equal(s.Scripts, []string{scriptChildStallScan}) {
		t.Errorf("scanner is listed as %+v, want its script and prompts too", s)
	}
	if c := byName["cluster"]; c.ScriptsOnly || len(c.Scripts) != 0 {
		t.Errorf("cluster is listed as %+v, want no scripts", c)
	}
	// And the run's recorded entry is offered the same.
	rec, err := tr.g.reg.Get(context.Background(), scriptRunKey)
	if err != nil || rec == nil {
		t.Fatalf("the run's record: %v", err)
	}
	entry, _ := rec.TaskRefFor(origin.TaskID)
	if entry.TriggerScript != scriptRunScript {
		t.Fatalf("the run's entry records script %q, want %q", entry.TriggerScript, scriptRunScript)
	}
	if again := tr.g.profileDelegateTargets(rec, entry); !slices.EqualFunc(again.Targets, got.Targets, func(a, b lib.DelegateTarget) bool {
		return a.Name == b.Name && slices.Equal(a.Scripts, b.Scripts) && a.ScriptsOnly == b.ScriptsOnly
	}) {
		t.Fatalf("the run's entry is offered %+v, its submission %+v", again, got)
	}
	var entries []lib.DelegateTask
	for _, d := range got.Targets {
		for _, sc := range d.Scripts {
			entries = append(entries, scriptEntry(d.Name, sc, "p1", "us-east1", "prod"))
		}
	}
	children, _, _ := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID, delegateBatchArtifact(t, entries...), len(entries))
	if len(children) != len(entries) {
		t.Fatalf("the listed scripts minted %v, want %d children", children, len(entries))
	}
}

// Every other parent's targets are as they were: a prompt run's carry no
// advertisement and no scripts and leave a scriptsOnly profile off, and so
// does a profile task a person started.
func TestOtherParentsTargetsCarryNoScripts(t *testing.T) {
	t.Parallel()
	t.Run("a prompt run", func(t *testing.T) {
		t.Parallel()
		tr := startTriggerRig(t, func(c *Config) { c.DelegationWidthMax = 4 })
		origin, _ := startScriptRun(t, tr, "fleet-audit", "", nil)
		got := targetsOn(t, &origin)
		if names := targetNames(got); !slices.Equal(names, []string{"cluster", "fleet-audit", "scanner"}) {
			t.Fatalf("a prompt run's targets = %v", names)
		}
		assertNoScriptKeys(t, &origin)
	})
	t.Run("a person's profile task", func(t *testing.T) {
		t.Parallel()
		r := startDelegateTargetsRig(t)
		for _, c := range scriptChildCards() {
			r.g.profiles.put(c.Name, c)
		}
		origin := rootOn(t, r, "console:tab-no-scripts", "chat")
		if names := targetNames(targetsOn(t, origin)); slices.Contains(names, "helpers") || !slices.Contains(names, "scanner") {
			t.Fatalf("chat's targets = %v; want scanner and not helpers", names)
		}
		assertNoScriptKeys(t, origin)
	})
}

// assertNoScriptKeys fails when env's delegateTargets part names a script in
// any key.
func assertNoScriptKeys(t *testing.T, env *lib.Envelope) {
	t.Helper()
	for _, p := range messageParts(t, env) {
		if p.Kind == "data" && strings.Contains(string(p.Data), `"delegateTargets"`) && strings.Contains(strings.ToLower(string(p.Data)), `script`) {
			t.Fatalf("the targets part names a script: %s", p.Data)
		}
	}
}

// A card that takes no target lists scripts, but a script child runs only on
// a cluster: the list offers it none (and leaves it off when it takes scripts
// alone), and a script child asked for anyway is refused with the same check,
// so the list and the mint agree.
func TestAScriptChildToAProfileThatTakesNoTargetIsNeitherListedNorMinted(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, func(c *Config) { c.DelegationWidthMax = 4 })
	tr.g.profiles.put("tidy", &lib.AgentCard{Name: "tidy", Tiers: []string{"read", "unattended"}, Scripts: []string{scriptChildStallScan}})
	tr.g.profiles.put("tidy-only", &lib.AgentCard{Name: "tidy-only", Tiers: []string{"read", "unattended"}, ScriptsOnly: true,
		Scripts: []string{scriptChildStallScan}})
	origin, _ := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
	got := targetsOn(t, &origin)
	byName := map[string]lib.DelegateTarget{}
	for _, d := range got.Targets {
		byName[d.Name] = d
	}
	if d, ok := byName["tidy"]; !ok || len(d.Scripts) != 0 || d.ScriptsOnly {
		t.Errorf("tidy is listed as %+v (listed %v), want it listed for prompts with no scripts", d, ok)
	}
	if d, ok := byName["tidy-only"]; ok {
		t.Errorf("tidy-only is listed as %+v, want it left off: it takes scripts alone and can run none here", d)
	}
	for _, addressee := range []string{"tidy", "tidy-only"} {
		t.Run(addressee, func(t *testing.T) {
			tr := startTriggerRig(t, func(c *Config) { c.DelegationWidthMax = 4 })
			tr.g.profiles.put("tidy", &lib.AgentCard{Name: "tidy", Tiers: []string{"read", "unattended"}, Scripts: []string{scriptChildStallScan}})
			tr.g.profiles.put("tidy-only", &lib.AgentCard{Name: "tidy-only", Tiers: []string{"read", "unattended"}, ScriptsOnly: true,
				Scripts: []string{scriptChildStallScan}})
			origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
			children, end, refusals := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID,
				delegateBatchArtifact(t, lib.DelegateTask{Addressee: addressee, Script: scriptChildStallScan}), 0)
			want := fmt.Sprintf(noticeScriptNeedsCluster, addressee)
			if len(children) != 0 || !strings.Contains(end, want) || !strings.Contains(refusals, want) {
				t.Fatalf("children %v, end %q, told %q; want none, refused naming %q", children, end, refusals, want)
			}
		})
	}
}

// The gateway's log names a script child's script: on its "delegation minted"
// line, single or in a batch, and on the "delegation refused" line of a
// script child an entry check refused. A refusal of the whole request before
// the entries are checked names none, nor does a model child's line.
func TestAScriptChildsLogLinesNameItsScript(t *testing.T) {
	t.Parallel()
	start := func(t *testing.T, tweak func(*Config)) *triggerRig {
		logs := &lockedBuffer{}
		tr := startTriggerRigWithLogger(t, tweak, slog.New(slog.NewTextHandler(logs, nil)))
		tr.logs = logs
		return tr
	}
	minted := func(t *testing.T, tr *triggerRig, taskID, script string) {
		t.Helper()
		waitFor(t, "a minted line naming "+script, loggedContaining(tr.rig, "delegation minted", "parent="+taskID, "script="+script))
	}
	t.Run("a single script child", func(t *testing.T) {
		t.Parallel()
		tr := start(t, nil)
		origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
		delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID,
			delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod")), 1)
		minted(t, tr, origin.TaskID, scriptChildStallScan)
	})
	t.Run("a batch of script and model children", func(t *testing.T) {
		t.Parallel()
		tr := start(t, func(c *Config) { c.DelegationWidthMax = 4 })
		origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
		delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID, delegateBatchArtifact(t,
			scriptEntry("helpers", scriptChildStallScan, "p1", "us-east1", "prod"),
			scriptEntry("helpers", scriptChildDriftRecord, "p1", "us-east1", "dev"),
			lib.DelegateTask{Addressee: "cluster", Text: "read it", Parameters: targetParams("p1", "us-central1", "prod")}), 3)
		minted(t, tr, origin.TaskID, scriptChildStallScan)
		minted(t, tr, origin.TaskID, scriptChildDriftRecord)
		waitFor(t, "the model child's minted line", loggedContaining(tr.rig, "delegation minted", "parent="+origin.TaskID, "addressee=cluster"))
		for _, line := range strings.Split(tr.logs.String(), "\n") {
			if strings.Contains(line, "delegation minted") && strings.Contains(line, "addressee=cluster") && strings.Contains(line, "script=") {
				t.Fatalf("a model child's minted line names a script: %s", line)
			}
		}
	})
	t.Run("a refused script child", func(t *testing.T) {
		t.Parallel()
		tr := start(t, nil)
		origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
		delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID,
			delegateBatchArtifact(t, scriptEntry("helpers", "rm-everything", "p1", "us-east1", "prod")), 0)
		waitFor(t, "a refused line naming the script", loggedContaining(tr.rig, "delegation refused",
			"rule="+ruleDelegationUnknownScript, "script=rm-everything"))
	})
}

// A script run with no target of its own (a fleet-wide sweep) asks for a
// script child on a cluster the install's scope excludes by name, or on a
// project outside the declared scope: the gateway refuses both and mints
// nothing. The worker forwards a script's entries unfiltered, so this is
// where scope holds.
func TestANoTargetScriptRunsScriptChildOutsideTheInstallsScopeIsRefused(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name                       string
		project, location, cluster string
		notice                     string
	}{
		{"on a cluster the scope excludes", "p1", "us-east1", "secret", noticeTargetExcluded},
		{"on a project outside the declared scope", "p9", "us-east1", "prod", noticeTargetOutOfScope},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			scope := filepath.Join(t.TempDir(), "scope.json")
			decl := `{"present":true,"projects":["p1"],"exclude":{"clusters":[{"projectId":"p1","location":"us-east1","clusterName":"secret"}]}}`
			if err := os.WriteFile(scope, []byte(decl), 0o600); err != nil {
				t.Fatal(err)
			}
			tr := startTriggerRig(t, func(c *Config) { c.ScopeFile = scope })
			origin, parent := startScriptRun(t, tr, "fleet-audit", scriptRunScript, nil)
			artifact := delegateBatchArtifact(t, scriptEntry("helpers", scriptChildStallScan, tc.project, tc.location, tc.cluster))
			children, end, refusals := delegateOutcome(t, tr, parent, "fleet-audit", origin.TaskID, artifact, 0)
			if len(children) != 0 {
				t.Fatalf("a refused request minted %v", children)
			}
			target := fmt.Sprintf("%s/%s/%s", tc.project, tc.location, tc.cluster)
			want := fmt.Sprintf(tc.notice, target)
			if !strings.Contains(end, want) || !strings.Contains(refusals, want) {
				t.Fatalf("the delegation ended %q, told the parent %q; want both naming %q", end, refusals, want)
			}
		})
	}
}
