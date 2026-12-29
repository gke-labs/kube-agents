package capability

import (
	"encoding/json"
	"strings"
	"testing"
)

// The run claims (#4685, Track 7): requester, interactive and scheduledRun,
// read and checked, never minted here.

var (
	testRequester    = Requester{Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcdef"}
	otherRequester   = Requester{Backend: "slack", Subject: "hmac:fedcba9876543210fedcba9876543210"}
	testScheduledRun = ScheduledRun{Origin: "user", Schedule: "kubeagents-system/daily-report"}
	otherRun         = ScheduledRun{Origin: "user", Schedule: "kubeagents-system/weekly-report"}
)

func ptr[T any](v T) *T { return &v }

// interactiveGrant is a read grant a human turn started.
func interactiveGrant() Entry {
	e := profileGrant(TierRead, "tse")
	e.Requester = ptr(testRequester)
	e.Interactive = true
	return e
}

// scheduledGrant is a read grant a user schedule's run carries: its creator
// as requester, the schedule, and no interactive.
func scheduledGrant() Entry {
	e := profileGrant(TierRead, "tse")
	e.Requester = ptr(testRequester)
	e.ScheduledRun = ptr(testScheduledRun)
	return e
}

func TestTheRunClaimsValidate(t *testing.T) {
	for name, e := range map[string]Entry{
		"interactive with a requester":                    interactiveGrant(),
		"a requester alone":                               func() Entry { e := profileGrant(TierRead, "tse"); e.Requester = ptr(testRequester); return e }(),
		"a scheduled run alone":                           func() Entry { e := profileGrant(TierRead, "tse"); e.ScheduledRun = ptr(testScheduledRun); return e }(),
		"a scheduled run and a requester, no interactive": scheduledGrant(),
		"interactive at a non-profile tier":               func() Entry { e := interactiveGrant(); e.Tier, e.Profile = TierDeveloperTeam, ""; return e }(),
		"a requester on another backend":                  func() Entry { e := interactiveGrant(); e.Requester.Backend = "gchat"; return e }(),
	} {
		if err := e.Validate(); err != nil {
			t.Errorf("%s: should validate: %v", name, err)
		}
	}
}

func TestTheRunClaimsRefuseBadCombinations(t *testing.T) {
	trig := scheduleTrigger
	for _, tc := range []struct {
		name string
		edit func(*Entry)
		rule string
	}{
		{"interactive with no requester", func(e *Entry) { e.Requester = nil }, "interactive and names no requester"},
		{"interactive at the unattended tier", func(e *Entry) { e.Tier = TierUnattended }, "interactive at the unattended tier"},
		{"interactive with a trigger", func(e *Entry) { e.Trigger = &trig }, "interactive and names a trigger"},
		{"interactive with a trigger at the unattended tier", func(e *Entry) { e.Tier, e.Trigger = TierUnattended, &trig }, "interactive and names a trigger"},
		{"interactive with a scheduled run", func(e *Entry) { e.ScheduledRun = ptr(testScheduledRun) }, "interactive and names a scheduled run"},
	} {
		e := interactiveGrant()
		tc.edit(&e)
		t.Run(tc.name, func(t *testing.T) { mustRefuse(t, e.Validate(), tc.rule) })
	}
	for _, tc := range []struct {
		name string
		edit func(*Entry)
		rule string
	}{
		{"a scheduled run with a trigger", func(e *Entry) { e.Trigger = &trig }, "both a scheduled run and a trigger"},
		{"a scheduled run with a trigger at the unattended tier", func(e *Entry) { e.Tier, e.Trigger = TierUnattended, &trig }, "both a scheduled run and a trigger"},
		{"a scheduled run at the unattended tier", func(e *Entry) { e.Tier = TierUnattended }, "scheduled run at the unattended tier"},
		{"a scheduled run, interactive", func(e *Entry) { e.Interactive = true }, "interactive and names a scheduled run"},
	} {
		e := scheduledGrant()
		tc.edit(&e)
		t.Run(tc.name, func(t *testing.T) { mustRefuse(t, e.Validate(), tc.rule) })
	}
}

func TestTheRunClaimsRefuseBadShapes(t *testing.T) {
	for name, r := range map[string]Requester{
		"an empty backend":         {Backend: "", Subject: testRequester.Subject},
		"an uppercase backend":     {Backend: "Slack", Subject: testRequester.Subject},
		"a dotted backend":         {Backend: "sl.ack", Subject: testRequester.Subject},
		"a raw user id":            {Backend: "slack", Subject: "U012ABCDEF"},
		"no hmac prefix":           {Backend: "slack", Subject: "0123456789abcdef0123456789abcdef"},
		"uppercase hex":            {Backend: "slack", Subject: "hmac:0123456789ABCDEF0123456789abcdef"},
		"31 hex digits":            {Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcde"},
		"33 hex digits":            {Backend: "slack", Subject: "hmac:0123456789abcdef0123456789abcdef0"},
		"a non-hex digit":          {Backend: "slack", Subject: "hmac:0123456789abcdeg0123456789abcdef"},
		"an empty subject":         {Backend: "slack", Subject: ""},
		"an uppercase hmac prefix": {Backend: "slack", Subject: "HMAC:0123456789abcdef0123456789abcdef"},
	} {
		e := profileGrant(TierRead, "tse")
		e.Requester = ptr(r)
		t.Run("requester "+name, func(t *testing.T) { mustRefuse(t, e.Validate(), "requester whose shape is not valid") })
	}
	for name, s := range map[string]ScheduledRun{
		"a builtin origin":       {Origin: "builtin", Schedule: testScheduledRun.Schedule},
		"an empty origin":        {Origin: "", Schedule: testScheduledRun.Schedule},
		"no namespace":           {Origin: "user", Schedule: "daily-report"},
		"an empty namespace":     {Origin: "user", Schedule: "/daily-report"},
		"an empty name":          {Origin: "user", Schedule: "kubeagents-system/"},
		"a dotted name":          {Origin: "user", Schedule: "kubeagents-system/daily.report"},
		"three segments":         {Origin: "user", Schedule: "kubeagents-system/a/b"},
		"an uppercase name":      {Origin: "user", Schedule: "kubeagents-system/Daily"},
		"a name past 63 bytes":   {Origin: "user", Schedule: "kubeagents-system/" + strings.Repeat("a", 64)},
		"a namespace with a dot": {Origin: "user", Schedule: "kube.system/daily"},
	} {
		e := profileGrant(TierRead, "tse")
		e.ScheduledRun = ptr(s)
		t.Run("scheduled run "+name, func(t *testing.T) { mustRefuse(t, e.Validate(), "scheduled run whose shape is not valid") })
	}
}

// A hop never carries interactive (a root grant's alone), and carries its
// parent's requester and scheduled run unchanged.
func TestAHopCarriesTheRunClaims(t *testing.T) {
	hopOf := func(parent Entry, edit func(*Entry)) Entry {
		c := parent
		c.Delegate = podB
		// A child never carries interactive (root-only, q3 A); a case
		// that tests keeping it sets it back.
		c.Interactive = false
		if c.Requester != nil {
			c.Requester = ptr(*c.Requester)
		}
		if c.ScheduledRun != nil {
			c.ScheduledRun = ptr(*c.ScheduledRun)
		}
		edit(&c)
		return c
	}
	plain := profileGrant(TierRead, "tse")
	withRequester := profileGrant(TierRead, "tse")
	withRequester.Requester = ptr(testRequester)
	for _, tc := range []struct {
		name   string
		parent Entry
		edit   func(*Entry)
		rule   string // "" = narrows
	}{
		// interactive is root-only (q3 A): a hop never carries it, kept or
		// gained, and dropping it is how every child of the human's turn
		// starts.
		{"interactive kept", interactiveGrant(), func(c *Entry) { c.Interactive = true }, "only a root grant may be"},
		{"interactive dropped", interactiveGrant(), func(c *Entry) { c.Interactive = false }, ""},
		{"interactive gained", withRequester, func(c *Entry) { c.Interactive = true }, "only a root grant may be"},
		{"interactive gained with a requester", plain, func(c *Entry) { c.Interactive, c.Requester = true, ptr(testRequester) }, "only a root grant may be"},
		{"requester changed", interactiveGrant(), func(c *Entry) { c.Requester = ptr(otherRequester) }, "parent's requester"},
		{"requester dropped", withRequester, func(c *Entry) { c.Requester = nil }, "parent's requester"},
		{"requester added", plain, func(c *Entry) { c.Requester = ptr(testRequester) }, "parent's requester"},
		{"scheduled run kept", scheduledGrant(), func(*Entry) {}, ""},
		{"scheduled run changed", scheduledGrant(), func(c *Entry) { c.ScheduledRun = ptr(otherRun) }, "parent's scheduled run"},
		{"scheduled run dropped", scheduledGrant(), func(c *Entry) { c.ScheduledRun = nil }, "parent's scheduled run"},
		{"scheduled run added", withRequester, func(c *Entry) { c.ScheduledRun = ptr(testScheduledRun) }, "parent's scheduled run"},
		{"scheduled run's requester dropped", scheduledGrant(), func(c *Entry) { c.Requester = nil }, "parent's requester"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			err := Narrows(tc.parent, hopOf(tc.parent, tc.edit))
			if tc.rule == "" {
				if err != nil {
					t.Fatalf("should narrow: %v", err)
				}
				return
			}
			mustRefuse(t, err, tc.rule)
		})
	}
}

// askRun asks profile.run with run claims over the wire, as a dispatcher
// that mints them will.
func askRun(t *testing.T, s *fakeStore, caller string, ref Ref, claims RunClaims) Response {
	t.Helper()
	nc := serveVerifier(t, s)
	body, err := json.Marshal(Request{
		Ref: ref, Verb: VerbProfileRun, Resource: targetInScope, Profile: "tse", Tier: TierRead,
		Requester: claims.Requester, Interactive: claims.Interactive, ScheduledRun: claims.ScheduledRun,
	})
	if err != nil {
		t.Fatal(err)
	}
	return rawAsk(t, nc, caller, body)
}

// A scheduled run can't be dropped on any hop: the walk holds every link,
// so a grandchild that drops it at the second hop is refused, and one that
// keeps it all the way down is permitted.
func TestAScheduledRunSurvivesEveryHop(t *testing.T) {
	const podC = "chat-cccc33"
	chain := func(grandchildRun *ScheduledRun) (*fakeStore, Ref) {
		s := newStore()
		root := s.write(t, rootKey(t, gwTask), scheduledGrant())
		child := scheduledGrant()
		child.Delegate, child.Parent = podB, &root
		childRef := s.write(t, hopKey(t, podA, 0), child)
		grandchild := scheduledGrant()
		grandchild.ScheduledRun = grandchildRun
		grandchild.Delegate, grandchild.Parent = podC, &childRef
		return s, s.write(t, hopKey(t, podB, 0), grandchild)
	}
	s, ref := chain(ptr(testScheduledRun))
	got := askRun(t, s, podC, ref, RunClaims{Requester: ptr(testRequester), ScheduledRun: ptr(testScheduledRun)})
	if !got.Allowed {
		t.Fatalf("a grandchild keeping the scheduled run should be permitted: %+v", got)
	}
	s, ref = chain(nil)
	got = askRun(t, s, podC, ref, RunClaims{Requester: ptr(testRequester)})
	if got.Allowed || got.Reason != WalkRefused {
		t.Fatalf("a grandchild dropping the scheduled run should be refused by the walk: %+v", got)
	}
}

// profile.run permits only when each run claim the request names is the
// grant's, both ways, as with the trigger, and says it checked them. The one
// unchecked permit, a request naming none against a grant binding some, is
// TestAStrippedRequestNeverPassesAClaimGatedCheck's.
func TestPermitsProfileMatchesTheRunClaims(t *testing.T) {
	interactive := interactiveGrant()
	scheduled := scheduledGrant()
	plain := profileGrant(TierRead, "tse")
	asIn := func(e Entry) RunClaims {
		return RunClaims{Requester: e.Requester, Interactive: e.Interactive, ScheduledRun: e.ScheduledRun}
	}
	for _, tc := range []struct {
		name   string
		e      Entry
		claims RunClaims
		rule   string
	}{
		{"an interactive grant's own claims", interactive, asIn(interactive), ""},
		{"a scheduled grant's own claims", scheduled, asIn(scheduled), ""},
		{"none against a plain grant", plain, RunClaims{}, ""},
		{"an equal copy of the requester", interactive, RunClaims{Requester: ptr(testRequester), Interactive: true}, ""},
		{"a requester the grant lacks", plain, RunClaims{Requester: ptr(testRequester)}, "requester is not the grant's"},
		{"no requester against a grant with one", interactive, RunClaims{Interactive: true}, "requester is not the grant's"},
		{"another requester", interactive, RunClaims{Requester: ptr(otherRequester), Interactive: true}, "requester is not the grant's"},
		{"interactive the grant lacks", scheduled, RunClaims{Requester: ptr(testRequester), Interactive: true, ScheduledRun: ptr(testScheduledRun)}, "interactive claim is not the grant's"},
		{"no interactive against an interactive grant", interactive, RunClaims{Requester: ptr(testRequester)}, "interactive claim is not the grant's"},
		{"a scheduled run the grant lacks", plain, RunClaims{ScheduledRun: ptr(testScheduledRun)}, "scheduled run is not the grant's"},
		{"no scheduled run against a grant with one", scheduled, RunClaims{Requester: ptr(testRequester)}, "scheduled run is not the grant's"},
		{"another scheduled run", scheduled, RunClaims{Requester: ptr(testRequester), ScheduledRun: ptr(otherRun)}, "scheduled run is not the grant's"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			checked, err := PermitsProfile(tc.e, "tse", TierRead, targetInScope, nil, tc.claims)
			if tc.rule == "" {
				if err != nil || !checked {
					t.Fatalf("should be permitted, checked: checked %v, err %v", checked, err)
				}
				return
			}
			mustRefuse(t, err, tc.rule)
			if checked {
				t.Fatal("a refusal says it checked the claims")
			}
		})
	}
}

// Over the wire: the verifier reads the request's run claims, permits the
// grant's own as checked, and refuses one the grant lacks. A request naming
// none (a dispatcher from before #7644) is TestAStrippedRequestNeverPassesAClaimGatedCheck's.
func TestTheVerifierMatchesTheRunClaimsAgainstTheGrant(t *testing.T) {
	s := newStore()
	ref := s.write(t, rootKey(t, gwTask), interactiveGrant())
	if got := askRun(t, s, podA, ref, RunClaims{Requester: ptr(testRequester), Interactive: true}); !got.Allowed || !got.RunClaimsChecked {
		t.Fatalf("the grant's own claims should be permitted, checked: %+v", got)
	}
	if got := askRun(t, s, podA, ref, RunClaims{Requester: ptr(testRequester)}); got.Allowed || !strings.Contains(got.Reason, "interactive claim is not the grant's") {
		t.Fatalf("some but not all of the grant's claims should be refused: %+v", got)
	}
	plain := s.write(t, rootKey(t, "gw-task-2"), profileGrant(TierRead, "tse"))
	if got := askRun(t, s, podA, plain, RunClaims{ScheduledRun: ptr(testScheduledRun)}); got.Allowed || !strings.Contains(got.Reason, "scheduled run is not the grant's") {
		t.Fatalf("a scheduled run the grant lacks should be refused: %+v", got)
	}
}

// The run claims on any other verb are refused rather than ignored.
func TestTheRunClaimsOnAnotherVerbAreRefused(t *testing.T) {
	for name, req := range map[string]Request{
		"requester":     {Requester: ptr(testRequester)},
		"interactive":   {Interactive: true},
		"scheduled run": {ScheduledRun: ptr(testScheduledRun)},
	} {
		t.Run(name, func(t *testing.T) {
			s := newStore()
			root := s.write(t, rootKey(t, gwTask), profileGrant(TierRead, "tse"))
			nc := serveVerifier(t, s)
			req.Ref, req.Verb, req.Resource = root, VerbTaskExecute, targetInScope
			body, err := json.Marshal(req)
			if err != nil {
				t.Fatal(err)
			}
			got := rawAsk(t, nc, podA, body)
			if got.Allowed || !strings.Contains(got.Reason, "only read for profile.run") {
				t.Errorf("got %+v, want a refusal naming profile.run", got)
			}
		})
	}
}

// The grant's JSON spells the claims as the request does.
func TestTheRunClaimsJSONKeys(t *testing.T) {
	raw, err := json.Marshal(scheduledGrant())
	if err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{`"requester":{"backend":"slack","subject":"hmac:`, `"scheduledRun":{"origin":"user","schedule":"kubeagents-system/daily-report"}`} {
		if !strings.Contains(string(raw), key) {
			t.Errorf("grant JSON %s lacks %s", raw, key)
		}
	}
	if strings.Contains(string(raw), "interactive") {
		t.Errorf("a grant that is not interactive omits the key: %s", raw)
	}
	raw, _ = json.Marshal(interactiveGrant())
	if !strings.Contains(string(raw), `"interactive":true`) {
		t.Errorf("an interactive grant says so: %s", raw)
	}
}

// TestAnAllowedProfileRunSaysItCheckedTheRunClaims: the verifier says on
// every profile.run it allows that it compared the run claims, so a caller
// minting them into a credential can fail closed on a verifier from before
// the claims, which drops them unchecked and never says so.
func TestAnAllowedProfileRunSaysItCheckedTheRunClaimsResponse(t *testing.T) {
	var r Response
	if err := json.Unmarshal([]byte(`{"allowed":true}`), &r); err != nil {
		t.Fatal(err)
	}
	if r.RunClaimsChecked {
		t.Fatal("an older verifier's answer reads as having checked the claims")
	}
	b, err := json.Marshal(Response{Allowed: true, RunClaimsChecked: true})
	if err != nil || !strings.Contains(string(b), `"runClaimsChecked":true`) {
		t.Fatalf("the field is not on the wire: %s %v", b, err)
	}
}

// TestAnUnattendedModeTierUnderAnotherNameTakesNoInteractiveOrScheduledRun:
// a tier an install loads in unattended mode, whatever it is named, is
// unattended (no task.execute), so neither run claim validates there.
func TestAnUnattendedModeTierUnderAnotherNameTakesNoInteractiveOrScheduledRun(t *testing.T) {
	restoreTiers(t)
	LoadTiers([]TierDefinition{{Name: "read", Mode: TierModeInteractive}, {Name: "nightly", Mode: TierModeUnattended}})
	base := Entry{Tier: "nightly", Scope: "project/P", Delegate: podA, Profile: "tse"}
	interactive := base
	interactive.Interactive, interactive.Requester = true, ptr(testRequester)
	mustRefuse(t, interactive.Validate(), "interactive at the unattended tier")
	scheduled := base
	scheduled.Requester, scheduled.ScheduledRun = ptr(testRequester), ptr(testScheduledRun)
	mustRefuse(t, scheduled.Validate(), "scheduled run at the unattended tier")
}

// The planner's three-layer test, layer 1 (layer 2 is the dispatcher's
// TestAStrippedRequestNeverPassesAClaimGatedCheck; layer 3 is the broker's
// test_a_stripped_request_never_passes_a_claim_gated_check), as the downgrade
// (#7733) leaves it: a request with every run claim stripped, against a grant
// binding requester and interactive, is permitted (a dispatcher from before
// #7644 forwards none) but never as checked, so no caller mints a claim for
// it. A request with only some stripped still differs from the grant, and is
// refused both by PermitsProfile and over the wire. Every grant that binds a
// claim gets the downgrade; one binding none answers a claimless request as
// checked, the claims being equal. A grant binding a scheduled run never
// gets it: that claim restricts, so stripping it is refused.
func TestAStrippedRequestNeverPassesAClaimGatedCheck(t *testing.T) {
	// A scheduled run is a deny marker, not an authority, so a grant binding
	// one never gets the downgrade: a request stripped of it is refused.
	t.Run("every claim stripped against a scheduled grant", func(t *testing.T) {
		if _, err := PermitsProfile(scheduledGrant(), "tse", TierRead, targetInScope, nil, RunClaims{}); err == nil {
			t.Fatal("PermitsProfile permitted a claimless request against a grant binding a scheduled run")
		}
		s := newStore()
		ref := s.write(t, rootKey(t, gwTask), scheduledGrant())
		if got := askRun(t, s, podA, ref, RunClaims{}); got.Allowed || got.RunClaimsChecked {
			t.Fatalf("the verifier answered %+v; want refused", got)
		}
	})
	for name, g := range map[string]Entry{
		"an interactive grant": interactiveGrant(),
	} {
		t.Run("every claim stripped against "+name, func(t *testing.T) {
			checked, err := PermitsProfile(g, "tse", TierRead, targetInScope, nil, RunClaims{})
			if err != nil || checked {
				t.Fatalf("PermitsProfile: checked %v, err %v; want permitted unchecked", checked, err)
			}
			s := newStore()
			ref := s.write(t, rootKey(t, gwTask), g)
			if got := askRun(t, s, podA, ref, RunClaims{}); !got.Allowed || got.RunClaimsChecked {
				t.Fatalf("the verifier answered %+v; want allowed, unchecked", got)
			}
		})
	}
	for name, stripped := range map[string]RunClaims{
		"interactive stripped":   {Requester: ptr(testRequester)},
		"the requester stripped": {Interactive: true},
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := PermitsProfile(interactiveGrant(), "tse", TierRead, targetInScope, nil, stripped); err == nil {
				t.Fatal("PermitsProfile permitted a partly stripped request")
			}
			s := newStore()
			ref := s.write(t, rootKey(t, gwTask), interactiveGrant())
			if got := askRun(t, s, podA, ref, stripped); got.Allowed || got.RunClaimsChecked {
				t.Fatalf("the verifier answered a partly stripped request %+v", got)
			}
		})
	}
	// The rest of the grant still binds: a claimless request is refused on
	// another profile or tier, as any request is.
	g := interactiveGrant()
	if _, err := PermitsProfile(g, "other", TierRead, targetInScope, nil, RunClaims{}); err == nil {
		t.Error("the downgrade permitted another profile")
	}
	if _, err := PermitsProfile(g, "tse", TierRead, targetInScope, &Trigger{Name: "nightly", Origin: "builtin"}, RunClaims{}); err == nil {
		t.Error("the downgrade permitted a trigger the grant lacks")
	}
	// A plain grant and a claimless request are equal, so checked.
	if checked, err := PermitsProfile(profileGrant(TierRead, "tse"), "tse", TierRead, targetInScope, nil, RunClaims{}); err != nil || !checked {
		t.Errorf("none against a plain grant: checked %v, err %v; want checked", checked, err)
	}
}
