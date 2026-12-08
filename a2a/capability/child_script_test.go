package capability

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
)

func childScriptGrant(script string) Entry {
	e := profileGrant(TierRead, "cluster")
	e.ChildScript = script
	return e
}

// The child-script claim (#8282) is a read grant's alone, on a profile grant,
// never beside a trigger or interactive, and only a valid script name.
func TestAChildScriptIsForAReadProfileGrantAlone(t *testing.T) {
	if err := childScriptGrant("drift-record").Validate(); err != nil {
		t.Fatalf("a read grant with a child script should validate: %v", err)
	}
	unattended := profileGrant(TierUnattended, "cluster")
	unattended.ChildScript = "drift-record"
	mustRefuse(t, unattended.Validate(), "child script at a tier that is not read")

	trig := Trigger{Name: "schedule/compliance-audit", Origin: "builtin", Stream: "compliance-audit"}
	withTrigger := childScriptGrant("drift-record")
	withTrigger.Trigger = &trig
	mustRefuse(t, withTrigger.Validate(), "")

	interactive := childScriptGrant("drift-record")
	interactive.Interactive = true
	req := testRequester
	interactive.Requester = &req
	mustRefuse(t, interactive.Validate(), "interactive and names a child script")

	for _, bad := range []string{"a.b", "../x", "A", "x/y", " "} {
		mustRefuse(t, childScriptGrant(bad).Validate(), "child script whose name is not valid")
	}
	noProfile := Entry{Tier: TierPlatform, Scope: targetInScope, Delegate: podA, ChildScript: "drift-record"}
	mustRefuse(t, noProfile.Validate(), "")
}

// askProfileRun sends a profile.run request naming a child script, which the
// client's CheckProfileRun doesn't carry.
func askProfileRun(t *testing.T, s *fakeStore, ref Ref, childScript string) Response {
	t.Helper()
	nc := serveVerifier(t, s)
	body, err := json.Marshal(Request{Ref: ref, Verb: VerbProfileRun, Resource: targetInScope, Profile: "cluster", Tier: TierRead, ChildScript: childScript})
	if err != nil {
		t.Fatal(err)
	}
	return rawAsk(t, nc, podA, body)
}

// profile.run permits only when the request's child script is the grant's,
// both ways, with no downgrade.
func TestTheVerifierMatchesTheChildScriptAgainstTheGrant(t *testing.T) {
	cases := []struct {
		name          string
		grant, asked  string
		allowed       bool
		reasonContain string
	}{
		{"the grant's own script", "drift-record", "drift-record", true, ""},
		{"none against none", "", "", true, ""},
		{"another script", "drift-record", "retro-review", false, "child script is not the grant's"},
		{"none against one", "drift-record", "", false, "names no child script and the grant binds one"},
		{"one against none", "", "drift-record", false, "names a child script and the grant binds none"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s := newStore()
			ref := s.write(t, rootKey(t, gwTask), childScriptGrant(tc.grant))
			got := askProfileRun(t, s, ref, tc.asked)
			if got.Allowed != tc.allowed || !strings.Contains(got.Reason, tc.reasonContain) {
				t.Errorf("got %+v, want allowed=%v with a reason naming %q", got, tc.allowed, tc.reasonContain)
			}
			// Checked only on a permit that compared a named script.
			if want := tc.allowed && tc.asked != ""; got.ChildScriptChecked != want {
				t.Errorf("childScriptChecked %v, want %v", got.ChildScriptChecked, want)
			}
		})
	}
	// The client's own check sends no child script, so it is refused against
	// a grant that binds one: a dispatcher that doesn't read the claim never
	// runs a script child's grant as a plain read task.
	s := newStore()
	ref := s.write(t, rootKey(t, gwTask), childScriptGrant("drift-record"))
	nc := serveVerifier(t, s)
	mustRefuse(t, clientAs(t, nc, podA).CheckProfileRun(context.Background(), ref, "cluster", TierRead, targetInScope, nil), "names no child script")
}

// The client hands back the verifier's answer, so a caller can see the child
// script was compared. An answer without the flag, as a verifier from before
// the claim gives, reads as not compared.
func TestTheClientSaysTheChildScriptWasCompared(t *testing.T) {
	s := newStore()
	ref := s.write(t, rootKey(t, gwTask), childScriptGrant("drift-record"))
	nc := serveVerifier(t, s)
	answer, err := clientAs(t, nc, podA).CheckProfileRunScript(context.Background(), ref, "cluster", TierRead, targetInScope, nil, "drift-record", RunClaims{})
	if err != nil || !answer.ChildScriptChecked {
		t.Fatalf("the grant's own script: %+v, %v; want a permit with childScriptChecked", answer, err)
	}
	var older Response
	if err := json.Unmarshal([]byte(`{"allowed":true,"requestId":"r"}`), &older); err != nil || older.ChildScriptChecked {
		t.Fatalf("an older verifier's permit reads as checked: %+v, %v", older, err)
	}
}

// A child script on any other verb is refused rather than ignored.
func TestAChildScriptOnAnotherVerbIsRefused(t *testing.T) {
	s := newStore()
	root := s.write(t, rootKey(t, gwTask), childScriptGrant("drift-record"))
	nc := serveVerifier(t, s)
	body, err := json.Marshal(Request{Ref: root, Verb: VerbTaskExecute, Resource: targetInScope, ChildScript: "drift-record"})
	if err != nil {
		t.Fatal(err)
	}
	got := rawAsk(t, nc, podA, body)
	if got.Allowed || !strings.Contains(got.Reason, "only read for profile.run") {
		t.Errorf("got %+v, want a refusal naming profile.run", got)
	}
}

// A hop is the same chain, so it runs the same script: it carries the child
// script unchanged, and can't add, drop or change it.
func TestAHopCarriesTheChildScriptUnchanged(t *testing.T) {
	for _, tc := range []struct{ name, parent, hop string }{
		{"changed", "drift-record", "retro-review"},
		{"dropped", "drift-record", ""},
		{"added", "", "drift-record"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if err := Narrows(childScriptGrant(tc.parent), childScriptGrant(tc.hop)); err == nil {
				t.Fatalf("Narrows let a hop go from %q to %q", tc.parent, tc.hop)
			}
			s := newStore()
			root := s.write(t, rootKey(t, gwTask), childScriptGrant(tc.parent))
			hop := childScriptGrant(tc.hop)
			hop.Delegate = podB
			hop.Parent = &root
			ref := s.write(t, hopKey(t, podA, 0), hop)
			nc := serveVerifier(t, s)
			body, err := json.Marshal(Request{Ref: ref, Verb: VerbProfileRun, Resource: targetInScope, Profile: "cluster", Tier: TierRead, ChildScript: tc.hop})
			if err != nil {
				t.Fatal(err)
			}
			if got := rawAsk(t, nc, podB, body); got.Allowed || got.Reason != WalkRefused {
				t.Errorf("got %+v, want the walk refused", got)
			}
		})
	}
	// Control: a hop that keeps the script is permitted.
	if err := Narrows(childScriptGrant("drift-record"), childScriptGrant("drift-record")); err != nil {
		t.Fatalf("a hop that keeps its parent's child script should narrow: %v", err)
	}
	s := newStore()
	root := s.write(t, rootKey(t, gwTask), childScriptGrant("drift-record"))
	hop := childScriptGrant("drift-record")
	hop.Delegate = podB
	hop.Parent = &root
	ref := s.write(t, hopKey(t, podA, 0), hop)
	nc := serveVerifier(t, s)
	body, err := json.Marshal(Request{Ref: ref, Verb: VerbProfileRun, Resource: targetInScope, Profile: "cluster", Tier: TierRead, ChildScript: "drift-record"})
	if err != nil {
		t.Fatal(err)
	}
	if got := rawAsk(t, nc, podB, body); !got.Allowed {
		t.Errorf("a hop that keeps its parent's child script should be permitted: %+v", got)
	}
}

func TestChildScriptFromAuthority(t *testing.T) {
	for name, raw := range map[string]string{
		"no block":       ``,
		"a null block":   `null`,
		"no key":         `{"grants":{"capability":{"key":"k","rev":1}}}`,
		"beside trigger": `{"grants":null,"trigger":null}`,
	} {
		got, err := ChildScriptFromAuthority(json.RawMessage(raw))
		if err != nil || got != "" {
			t.Errorf("%s: got %q, %v; want none", name, got, err)
		}
	}
	got, err := ChildScriptFromAuthority(json.RawMessage(`{"grants":null,"childScript":"drift-record"}`))
	if err != nil || got != "drift-record" {
		t.Errorf("got %q, %v; want drift-record", got, err)
	}
	for name, raw := range map[string]string{
		"a null value":               `{"childScript":null}`,
		"an empty value":             `{"childScript":""}`,
		"not a string":               `{"childScript":{"name":"drift-record"}}`,
		"a path":                     `{"childScript":"../drift-record"}`,
		"a dotted name":              `{"childScript":"drift.record"}`,
		"a case-variant key":         `{"ChildScript":"drift-record"}`,
		"a case-folded twin":         `{"childScript":"drift-record","CHILDSCRIPT":"retro-review"}`,
		"a duplicate key":            `{"childScript":"drift-record","childScript":"retro-review"}`,
		"the block isn't JSON":       `{`,
		"the block isn't an object":  `"drift-record"`,
		"trailing data in the block": `{"childScript":"drift-record"} {}`,
		"data after a null block":    `null {}`,
	} {
		if _, err := ChildScriptFromAuthority(json.RawMessage(raw)); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}
