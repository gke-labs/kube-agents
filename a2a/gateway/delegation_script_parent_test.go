package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A script run (#8282) is a trigger run whose submission names a script
// (`spec.script`). The gateway takes a model child from it exactly as from a
// prompt run's: the task record is the same, and these cases hold that,
// whichever worker sends the request, a script parent gets no check a prompt
// parent doesn't and skips none it does. The script matters only for a
// script child, which only a script run may ask for (#9052) and
// delegation_script_child_test.go covers.

// scriptParentOutcome is what one delegation came to: how the parent's
// delegation ended and each child minted, as `profile/tier/trigger`.
type scriptParentOutcome struct {
	end      string
	children []string
	refusals []string
	// records is each child's entry on the run's record, without its ids:
	// profile, tier, scope (its target), the scheduled mark, chain and depth.
	records []string
}

func runScriptParentCase(t *testing.T, script string, tc scriptParentCase) scriptParentOutcome {
	t.Helper()
	tr := startTriggerRig(t, func(c *Config) {
		if tc.width > 0 {
			c.DelegationWidthMax = tc.width
		}
		if tc.scope != "" {
			path := filepath.Join(t.TempDir(), "scope.json")
			if err := os.WriteFile(path, []byte(tc.scope), 0o600); err != nil {
				t.Fatal(err)
			}
			c.ScopeFile = path
		}
	})
	for _, c := range tc.cards {
		tr.g.profiles.put(c.Name, c)
	}
	ctx := context.Background()
	s := goodScheduleSubmit()
	s.Trigger.Script = script
	if reply := tr.submit(t, "schedule", s); reply.Refused != nil {
		t.Fatalf("refused: %+v", reply.Refused)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var origin lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &origin); err != nil {
		t.Fatal(err)
	}
	if claimed, err := capability.TriggerFromAuthority(origin.Authority); err != nil || claimed == nil || claimed.Script != script {
		t.Fatalf("the run's trigger = %+v, %v; want script %q", claimed, err, script)
	}
	parent := tr.execFor(t, &origin, "fleet-audit")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	for i, artifact := range tc.artifacts(t) {
		if err := parent.PublishArtifact(ctx, artifact); err != nil {
			t.Fatal(err)
		}
		if i < len(tc.artifacts(t))-1 {
			waitFor(t, "the first round's child", func() bool { return len(childSubmissions(t, tr)) > 0 })
		}
	}
	key := "trigger:schedule/kubeagents-system/compliance-audit"
	var out scriptParentOutcome
	waitFor(t, "the delegation to settle", func() bool {
		out.children = childSubmissions(t, tr)
		if rec, _ := tr.g.reg.Get(ctx, key); rec != nil {
			out.end = rec.delegationEndFor(origin.TaskID)
		}
		if tc.wantChildren == 0 {
			// The record's end is written before the refusal reaches the
			// parent's .in: wait for both.
			return out.end != "" && len(refusalsOn(t, tr.rig, "fleet-audit", origin.TaskID)) > 0
		}
		if tc.wantEnd {
			return len(refusalsOn(t, tr.rig, "fleet-audit", origin.TaskID)) > 0 && len(out.children) == tc.wantChildren
		}
		return len(out.children) == tc.wantChildren
	})
	// The record has caught up with every child submitted, then nothing more
	// arrives in a further moment.
	waitFor(t, "the record's children", func() bool {
		rec, _ := tr.g.reg.Get(ctx, key)
		return rec != nil && len(childrenOf(rec, origin.TaskID)) == len(out.children)
	})
	time.Sleep(200 * time.Millisecond)
	out.children = childSubmissions(t, tr)
	for _, r := range refusalsOn(t, tr.rig, "fleet-audit", origin.TaskID) {
		out.refusals = append(out.refusals, r.Text)
	}
	rec, err := tr.g.reg.Get(ctx, key)
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	out.end = rec.delegationEndFor(origin.TaskID)
	for _, c := range childrenOf(rec, origin.TaskID) {
		out.records = append(out.records, fmt.Sprintf("%s/%s/%s/scheduled=%t/chain=%s/depth=%d",
			c.Addressee, c.Tier, c.Scope, c.Scheduled, strings.Join(c.ProfileChain, ">"), c.Depth))
	}
	sort.Strings(out.records)
	return out
}

// childSubmissions is each child submission so far, as profile/tier/trigger,
// sorted.
func childSubmissions(t *testing.T, tr *triggerRig) []string {
	t.Helper()
	var out []string
	for _, m := range tr.submissions() {
		profile, tier, kind, _, ok := lib.ParseSubmitSubject(m.Subject)
		if !ok || kind != lib.SubmitKindChild {
			continue
		}
		var env lib.Envelope
		if err := json.Unmarshal(m.Data, &env); err != nil {
			t.Fatal(err)
		}
		trig, err := capability.TriggerFromAuthority(env.Authority)
		if err != nil {
			t.Fatal(err)
		}
		out = append(out, profile+"/"+tier+"/"+map[bool]string{true: "trigger", false: "no-trigger"}[trig != nil])
	}
	sort.Strings(out)
	return out
}

type scriptParentCase struct {
	name      string
	scope     string
	width     int
	cards     []*lib.AgentCard
	artifacts func(*testing.T) []lib.Artifact
	// wantChildren is how many children mint; with none, the delegation
	// ends with a refusal naming wantNotice. wantEnd waits for an end beside
	// the children (a later round refused while the first runs), which
	// the parent hears on its .in.
	wantChildren int
	wantEnd      bool
	wantNotice   string
}

func scriptChildTask(project, location, cluster string) lib.DelegateTask {
	return lib.DelegateTask{Addressee: "cluster", Text: "read it", Parameters: targetParams(project, location, cluster)}
}

// A scheduled run's parent always has the install's scope (a trigger
// submission names no target), so the parent-scope rule holds every child
// the install's scope admits; the scope and exclusion cases are where its
// children are bounded. The conformance row
// test_C_every_profile_parents_child_meets_the_parent_scope_rule holds the
// rule itself.
func TestAScriptParentsDelegationMeetsTheChecksAPromptParentsDoes(t *testing.T) {
	one := func(tasks ...lib.DelegateTask) func(*testing.T) []lib.Artifact {
		return func(t *testing.T) []lib.Artifact { return []lib.Artifact{delegateBatchArtifact(t, tasks...)} }
	}
	cases := []scriptParentCase{
		{name: "an in-scope cluster child is a read child with no trigger",
			artifacts: one(scriptChildTask("p1", "us-east1", "prod")), wantChildren: 1},
		{name: "an in-scope batch mints a read child per entry",
			artifacts: one(scriptChildTask("p1", "us-east1", "prod"), scriptChildTask("p1", "us-central1", "dev")), wantChildren: 2},
		{name: "a child outside the resolved scope is refused",
			artifacts: one(scriptChildTask("p2", "us-east1", "prod")), wantNotice: "p2"},
		{name: "one entry outside the scope refuses the whole batch",
			artifacts: one(scriptChildTask("p1", "us-east1", "prod"), scriptChildTask("p2", "us-east1", "prod")), wantNotice: "p2"},
		{name: "a child on an excluded cluster is refused",
			scope:     `{"present":true,"projects":["p1"],"exclude":{"clusters":[{"projectId":"p1","location":"us-east1","clusterName":"dropped"}]}}`,
			artifacts: one(scriptChildTask("p1", "us-east1", "dropped")), wantNotice: "dropped"},
		{name: "a profile that doesn't delegate is refused",
			cards:     []*lib.AgentCard{{Name: "fleet-audit", Tiers: []string{"read", "unattended"}}},
			artifacts: one(scriptChildTask("p1", "us-east1", "prod")), wantNotice: "isn't set up to hand tasks on"},
		// helpers-cluster's card lists unattended beside read, so a
		// scheduled run's child passes the unattended-card rule; scriptsOnly
		// still refuses a child that runs a prompt.
		{name: "a prompt child to a scripts-only profile that takes scheduled work is refused",
			cards:      []*lib.AgentCard{{Name: "helpers-cluster", Tiers: []string{"read", "unattended"}, ScriptsOnly: true, Parameters: clusterParams}},
			artifacts:  one(lib.DelegateTask{Addressee: "helpers-cluster", Text: "read it", Parameters: targetParams("p1", "us-east1", "prod")}),
			wantNotice: fmt.Sprintf(noticeProfileScriptsOnly, "helpers-cluster")},
		{name: "a child whose profile takes no scheduled work is refused",
			artifacts: one(lib.DelegateTask{Addressee: "readonly", Text: "look"}), wantNotice: fmt.Sprintf(noticeUnattendedChild, "readonly")},
		// The batch width is where the two differ (widthFor):
		// TestAScriptParentIsHeldToTheScriptWidthAndAPromptParentToTheSetting.
		// The request is decoded strictly, so a key its shape doesn't name,
		// such as a tier, makes it malformed: nothing it adds is read.
		{name: "a tier asked for on the request is malformed and mints nothing",
			artifacts: func(t *testing.T) []lib.Artifact {
				return []lib.Artifact{rawDelegateArtifact(t, map[string]any{"addressee": "cluster", "text": "fix it", "tier": "oncall",
					"parameters": targetParams("p1", "us-east1", "prod")})}
			},
			wantNotice: whyRequestMalformed},
		{name: "a second round while the first child runs is refused",
			artifacts: func(t *testing.T) []lib.Artifact {
				return []lib.Artifact{
					delegateBatchArtifact(t, scriptChildTask("p1", "us-east1", "prod")),
					delegateBatchArtifact(t, scriptChildTask("p1", "us-east1", "dev")),
				}
			},
			wantChildren: 1, wantEnd: true, wantNotice: "round"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			prompt := runScriptParentCase(t, "", tc)
			script := runScriptParentCase(t, "compliance-audit", tc)
			if script.end != prompt.end || strings.Join(script.children, ",") != strings.Join(prompt.children, ",") ||
				strings.Join(script.refusals, ",") != strings.Join(prompt.refusals, ",") ||
				strings.Join(script.records, ",") != strings.Join(prompt.records, ",") {
				t.Fatalf("a script parent's delegation came to %+v, a prompt parent's to %+v", script, prompt)
			}
			if len(script.children) != tc.wantChildren {
				t.Fatalf("children %v, want %d", script.children, tc.wantChildren)
			}
			for _, c := range script.children {
				if c != "cluster/"+string(capability.TierRead)+"/no-trigger" {
					t.Errorf("child %s, want a read child of cluster with no trigger", c)
				}
			}
			if tc.wantChildren == 0 && !strings.Contains(script.end, tc.wantNotice) {
				t.Errorf("the delegation ended %q, want a refusal naming %q", script.end, tc.wantNotice)
			}
			if (tc.wantChildren == 0 || tc.wantEnd) && !strings.Contains(strings.Join(script.refusals, "\n"), tc.wantNotice) {
				t.Errorf("the refusals to the parent %q, want one naming %q", script.refusals, tc.wantNotice)
			}
			for _, r := range script.records {
				if !strings.Contains(r, "/scheduled=true/") {
					t.Errorf("child %s lacks the scheduled mark a scheduled run's child carries", r)
				}
			}
		})
	}
}

// A script run's parent is offered and held to scriptDelegationWidth, whatever
// A2A_DELEGATION_WIDTH_MAX says, and a prompt parent to the setting (#9950): at
// a setting of 2, a batch of three is refused whole for the prompt parent and
// mints three children for the script parent.
func TestAScriptParentIsHeldToTheScriptWidthAndAPromptParentToTheSetting(t *testing.T) {
	tc := scriptParentCase{
		width: 2,
		artifacts: func(t *testing.T) []lib.Artifact {
			return []lib.Artifact{delegateBatchArtifact(t, scriptChildTask("p1", "us-east1", "a"), scriptChildTask("p1", "us-east1", "b"), scriptChildTask("p1", "us-east1", "c"))}
		},
	}
	prompt := tc
	prompt.wantNotice = "at most 2"
	if got := runScriptParentCase(t, "", prompt); len(got.children) != 0 || !strings.Contains(strings.Join(got.refusals, "\n"), "at most 2") {
		t.Fatalf("prompt parent: children %v, refusals %q; want none and a refusal naming 2", got.children, got.refusals)
	}
	script := tc
	script.wantChildren = 3
	if got := runScriptParentCase(t, "compliance-audit", script); len(got.children) != 3 || len(got.refusals) != 0 {
		t.Fatalf("script parent: children %v, refusals %q; want three and none", got.children, got.refusals)
	}
}

// At the default setting of 10, a script run's parent mints a whole batch of
// 16 (#9950): nothing in the batch path holds it to the setting.
func TestAScriptParentMintsABatchOfTheScriptWidthAtTheDefaultSetting(t *testing.T) {
	tasks := make([]lib.DelegateTask, 0, scriptDelegationWidth)
	for i := range scriptDelegationWidth {
		tasks = append(tasks, scriptChildTask("p1", "us-east1", fmt.Sprintf("c%02d", i)))
	}
	tc := scriptParentCase{
		width:        10,
		wantChildren: scriptDelegationWidth,
		artifacts:    func(t *testing.T) []lib.Artifact { return []lib.Artifact{delegateBatchArtifact(t, tasks...)} },
	}
	if got := runScriptParentCase(t, "compliance-audit", tc); len(got.children) != scriptDelegationWidth || len(got.refusals) != 0 || len(got.records) != scriptDelegationWidth {
		t.Fatalf("children %d, records %d, refusals %q; want %d, %d and none", len(got.children), len(got.records), got.refusals, scriptDelegationWidth, scriptDelegationWidth)
	}
}
