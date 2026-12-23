package gateway

import (
	"fmt"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A profile's spec.scheduledChildren (#9485), raw on its card, decides
// whether a scheduled run's child may run on it: Accept takes such children
// whatever its tiers, Refuse doesn't, and unset keeps the rule of a tier of
// the unattended mode, by mode. Any other value, which only a newer operator
// could write, is refused.
func TestCardTakesScheduledChildren(t *testing.T) {
	loadModeTiers(t)
	for _, tc := range []struct {
		name  string
		tiers []string
		value string
		want  bool
	}{
		{"unset, read alone", []string{"read"}, "", false},
		{"unset, the built-in unattended", []string{"read", "unattended"}, "", true},
		{"unset, a Tier resource of the unattended mode", []string{"read", "nightly"}, "", true},
		{"unset, an interactive Tier resource", []string{"read", "oncall"}, "", false},
		{"Accept, read alone", []string{"read"}, lib.ScheduledChildrenAccept, true},
		{"Refuse, the built-in unattended", []string{"read", "unattended"}, lib.ScheduledChildrenRefuse, false},
		{"Refuse, a Tier resource of the unattended mode", []string{"read", "nightly"}, lib.ScheduledChildrenRefuse, false},
		{"a value this gateway doesn't know, with unattended", []string{"read", "unattended"}, "Script", false},
		{"Accept spelled in lower case", []string{"read"}, "accept", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := cardTakesScheduledChildren(lib.AgentCard{Tiers: tc.tiers, ScheduledChildren: tc.value}); got != tc.want {
				t.Fatalf("cardTakesScheduledChildren(tiers %v, %q) = %v, want %v", tc.tiers, tc.value, got, tc.want)
			}
		})
	}
}

// The delegation holds a scheduled run's child, and every profile pinned to
// its target, to spec.scheduledChildren. A profile that sets Accept takes the
// child at read without listing unattended, so it gets no schedule of its
// own; one that sets Refuse is refused though it lists unattended. A pin is
// asked the same question: a pin that accepts lets the child onto its
// cluster without running schedules itself, and one that refuses keeps it off
// though it runs its own.
func TestAScheduledRunsChildFollowsScheduledChildren(t *testing.T) {
	prod := targetParams("p1", "us-east1", "prod")
	prodTarget := clusterTarget{Project: "p1", Location: "us-east1", Cluster: "prod"}
	pin := func(value string, tiers ...string) *lib.AgentCard {
		return &lib.AgentCard{Name: "prod-east", Tiers: tiers, ScheduledChildren: value, ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}}
	}
	for _, tc := range []struct {
		name        string
		cards       []*lib.AgentCard
		body        map[string]any
		wantProfile string
		notice      string
	}{
		{name: "Accept without unattended",
			cards:       []*lib.AgentCard{{Name: "kids", Tiers: []string{"read"}, ScheduledChildren: lib.ScheduledChildrenAccept}},
			body:        map[string]any{"addressee": "kids", "text": "look"},
			wantProfile: "kids"},
		{name: "Refuse with the built-in unattended",
			cards:  []*lib.AgentCard{{Name: "kids", Tiers: []string{"read", "unattended"}, ScheduledChildren: lib.ScheduledChildrenRefuse}},
			body:   map[string]any{"addressee": "kids", "text": "look"},
			notice: fmt.Sprintf(noticeRefusesScheduledChildren, "kids")},
		{name: "Refuse with a Tier resource of the unattended mode",
			cards:  []*lib.AgentCard{{Name: "kids", Tiers: []string{"read", "nightly"}, ScheduledChildren: lib.ScheduledChildrenRefuse}},
			body:   map[string]any{"addressee": "kids", "text": "look"},
			notice: fmt.Sprintf(noticeRefusesScheduledChildren, "kids")},
		{name: "unset with unattended, as before",
			cards:       []*lib.AgentCard{{Name: "kids", Tiers: []string{"read", "unattended"}}},
			body:        map[string]any{"addressee": "kids", "text": "look"},
			wantProfile: "kids"},
		{name: "unset with read alone, as before",
			cards:  []*lib.AgentCard{{Name: "kids", Tiers: []string{"read"}}},
			body:   map[string]any{"addressee": "kids", "text": "look"},
			notice: fmt.Sprintf(noticeUnattendedChild, "kids")},
		{name: "a value this gateway doesn't know",
			cards:  []*lib.AgentCard{{Name: "kids", Tiers: []string{"read", "unattended"}, ScheduledChildren: "Script"}},
			body:   map[string]any{"addressee": "kids", "text": "look"},
			notice: fmt.Sprintf(noticeUnattendedChild, "kids")},
		{name: "a pin that accepts without unattended",
			cards:       []*lib.AgentCard{pin(lib.ScheduledChildrenAccept, "read")},
			body:        map[string]any{"addressee": "cluster", "text": "look", "parameters": prod},
			wantProfile: "cluster"},
		{name: "a pin that refuses though it lists unattended",
			cards:  []*lib.AgentCard{pin(lib.ScheduledChildrenRefuse, "read", "unattended")},
			body:   map[string]any{"addressee": "cluster", "text": "look", "parameters": prod},
			notice: fmt.Sprintf(noticePinnedScheduledChildren, prodTarget, "prod-east")},
		{name: "a pin that refuses with no tiers on its card",
			cards:  []*lib.AgentCard{pin(lib.ScheduledChildrenRefuse)},
			body:   map[string]any{"addressee": "cluster", "text": "look", "parameters": prod},
			notice: fmt.Sprintf(noticePinnedScheduledChildren, prodTarget, "prod-east")},
		{name: "a pin with no tiers and no setting is not checked, as before",
			cards:       []*lib.AgentCard{pin("")},
			body:        map[string]any{"addressee": "cluster", "text": "look", "parameters": prod},
			wantProfile: "cluster"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			loadModeTiers(t)
			tr := startTriggerRig(t, nil)
			for _, c := range tc.cards {
				tr.g.profiles.put(c.Name, c)
			}
			origin, parent := startScheduledParent(t, tr)
			key := "trigger:schedule/kubeagents-system/compliance-audit"
			child, end := delegateFromScheduledParent(t, tr, key, origin, parent, tc.body)
			if tc.notice != "" {
				want := "reason: " + reasonDelegationRefused + " - " + noticeDelegationRefusedFor + tc.notice
				if child != nil || end != want {
					t.Fatalf("child %v, end %q; want no child and %q", child, end, want)
				}
				return
			}
			if child == nil {
				t.Fatalf("no child; the delegation ended %q", end)
			}
			if profile, tier, _, _, _ := lib.ParseSubmitSubject(child.Subject); profile != tc.wantProfile || tier != string(capability.TierRead) {
				t.Fatalf("child submitted on %s, want a read child of %s", child.Subject, tc.wantProfile)
			}
		})
	}
}

// TestNothingAModelReadsChangesUntilAProfileSetsRefuse holds the two refusal
// notices a scheduled run's parent reads to main's wording, byte for byte,
// wherever spec.scheduledChildren is unset (or holds a value this gateway
// doesn't know), and gives the new wording only to an explicit Refuse. The
// literals are main's text, not this file's constants, so a change to a
// constant that reaches the unset path fails here.
func TestNothingAModelReadsChangesUntilAProfileSetsRefuse(t *testing.T) {
	const mainChild = "kids doesn't take scheduled work, so a scheduled run can't hand it a task"
	const mainPin = "cluster p1/us-east1/prod is pinned to prod-east, which doesn't allow tier unattended"
	target := clusterTarget{Project: "p1", Location: "us-east1", Cluster: "prod"}
	for _, tc := range []struct {
		name string
		card lib.AgentCard
		ok   bool
		want string
	}{
		{"unset", lib.AgentCard{Name: "kids", Tiers: []string{"read"}}, true, mainChild},
		{"an unknown value", lib.AgentCard{Name: "kids", Tiers: []string{"read"}, ScheduledChildren: "Script"}, true, mainChild},
		{"no card", lib.AgentCard{}, false, mainChild},
		{"Refuse", lib.AgentCard{Name: "kids", Tiers: []string{"read", "unattended"}, ScheduledChildren: lib.ScheduledChildrenRefuse}, true,
			"kids doesn't take a scheduled run's tasks, so this run can't hand it one"},
	} {
		if got := unattendedChildNotice("kids", tc.card, tc.ok); got != tc.want {
			t.Errorf("%s: child notice %q, want %q", tc.name, got, tc.want)
		}
	}

	g := &Gateway{profiles: newProfileDirectory()}
	pin := func(sc string, tiers ...string) *lib.AgentCard {
		return &lib.AgentCard{Name: "prod-east", Tiers: tiers, ScheduledChildren: sc,
			ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}}
	}
	for _, tc := range []struct {
		name string
		card *lib.AgentCard
		want string
	}{
		{"an unset pin", pin("", "read"), mainPin},
		{"a pin with an unknown value", pin("Script", "read"), mainPin},
		{"a pin that refuses", pin(lib.ScheduledChildrenRefuse, "read", "unattended"),
			"cluster p1/us-east1/prod is pinned to prod-east, which doesn't take a scheduled run's tasks"},
	} {
		g.profiles.put(tc.card.Name, tc.card)
		err := g.checkPinnedScheduledChildren("cluster", &target)
		if err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: pin refusal %v, want it to carry %q", tc.name, err, tc.want)
		}
	}
}
