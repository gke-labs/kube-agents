package capability

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
)

// The scope a profile grant is minted with, and a target inside and outside
// it. The grant is a location's, so it contains a cluster target: under a
// project's own grant profile.run admits that project alone (projectGrant).
const (
	profileGrantScope = Scope("project/P/location/L")
	targetInScope     = Scope("project/P/location/L/cluster/C")
	targetOutOfScope  = Scope("project/Q/location/L/cluster/C")
	installScope      = Scope("namespace/kubeagents-system")
	// targetNamespace is a namespace of the cluster target, the scope of a
	// bound task (#3009, docs/designs/profile-namespace-bound.md row 2).
	targetNamespace = targetInScope + "/namespace/N"
	// exactNamespaceGrantRule is the part of the refusal that names the rule
	// for a target with a namespace.
	exactNamespaceGrantRule = "under a grant with exactly that scope alone"
)

// projectGrant is a read grant for profile tse whose scope is a project's
// (#6667, docs/designs/profile-reads-with-no-cluster.md row 3).
var projectGrant = Entry{Tier: TierRead, Scope: "project/P", Delegate: podA, Profile: "tse"}

// clusterGrant and namespaceGrant are read grants for profile tse on the
// cluster target and on one namespace of it (#3009).
var (
	clusterGrant   = Entry{Tier: TierRead, Scope: targetInScope, Delegate: podA, Profile: "tse"}
	namespaceGrant = Entry{Tier: TierRead, Scope: targetNamespace, Delegate: podA, Profile: "tse"}
	// claimedClusterGrant is clusterGrant with the run claims of a person's
	// turn, so an ask with no run claims under it is the downgrade.
	claimedClusterGrant = Entry{Tier: TierRead, Scope: targetInScope, Delegate: podA, Profile: "tse", Requester: ptr(testRequester), Interactive: true}
)

func profileGrant(tier Tier, profile string) Entry {
	return Entry{Tier: tier, Scope: profileGrantScope, Delegate: podA, Profile: profile}
}

func TestPermitsProfile(t *testing.T) {
	read := profileGrant(TierRead, "tse")
	for _, tc := range []struct {
		name    string
		e       Entry
		profile string
		tier    Tier
		target  Scope
		refuse  string // "" = allowed
	}{
		{"the grant's own profile, tier and an in-scope target", read, "tse", TierRead, targetInScope, ""},
		// #6667 row 3: under a project's grant, the project's own scope alone.
		{"a project grant runs its project's own scope", projectGrant, "tse", TierRead, "project/P", ""},
		{"a project grant admits no cluster of that project", projectGrant, "tse", TierRead, "project/P/location/L/cluster/C", "admits that project's scope alone"},
		{"a project grant admits no other project", projectGrant, "tse", TierRead, "project/Q", "outside the capability's scope"},
		// #3009: a target that names a namespace, under a grant with exactly
		// that scope alone. A grant that contains it is not enough.
		{"a namespace grant runs its own namespace", namespaceGrant, "tse", TierRead, targetNamespace, ""},
		{"a cluster grant admits no namespace of that cluster", clusterGrant, "tse", TierRead, targetNamespace, exactNamespaceGrantRule},
		{"a location grant admits no namespace of its clusters", read, "tse", TierRead, targetNamespace, exactNamespaceGrantRule},
		{"a namespace grant admits nothing below its namespace", namespaceGrant, "tse", TierRead, targetNamespace + "/pod/x", exactNamespaceGrantRule},
		{"a namespace grant admits no other namespace", namespaceGrant, "tse", TierRead, targetInScope + "/namespace/M", "outside the capability's scope"},
		{"a namespace grant admits no cluster", namespaceGrant, "tse", TierRead, targetInScope, "outside the capability's scope"},
		{"a project grant admits no namespace (the project rule answers first)", projectGrant, "tse", TierRead, "project/P/location/L/cluster/C/namespace/N", "admits that project's scope alone"},
		// The rule runs before the downgrade permit: each row here asks with
		// no run claims, and this grant binds some. The second row is the
		// control: that ask is the downgrade, which the grant permits for its
		// own cluster.
		{"a cluster grant that binds run claims admits no namespace on an ask with no claims", claimedClusterGrant, "tse", TierRead, targetNamespace, exactNamespaceGrantRule},
		{"a cluster grant that binds run claims runs its own cluster on an ask with no claims", claimedClusterGrant, "tse", TierRead, targetInScope, ""},
		// What the rule covers: the kind word `namespace` alone, the word of
		// the design's scope. A pair with another kind word is not a
		// namespace segment, and a cluster grant admits it as before.
		{"the kind `ns` is no namespace segment: a cluster grant admits it as before", clusterGrant, "tse", TierRead, targetInScope + "/ns/N", ""},
		{"the kind `Namespace` is no namespace segment: a cluster grant admits it as before", clusterGrant, "tse", TierRead, targetInScope + "/Namespace/N", ""},
		{"the kind `namespaces` is no namespace segment: a cluster grant admits it as before", clusterGrant, "tse", TierRead, targetInScope + "/namespaces/N", ""},
		// A scope that is not well-formed is refused before the rule reads it.
		{"a namespace segment with no name", clusterGrant, "tse", TierRead, targetInScope + "/namespace", "not a well-formed scope"},
		{"a namespace segment with an empty name", clusterGrant, "tse", TierRead, targetInScope + "/namespace/", "not a well-formed scope"},
		// Pass-through: targets with no namespace below another resource are as before.
		{"a cluster grant runs its own cluster", clusterGrant, "tse", TierRead, targetInScope, ""},
		{"the install's own namespace scope under its own grant", Entry{Tier: TierRead, Scope: installScope, Delegate: podA, Profile: "tse"}, "tse", TierRead, installScope, ""},
		{"an unattended grant runs its profile", profileGrant(TierUnattended, "triage"), "triage", TierUnattended, targetInScope, ""},
		{"a target outside the grant's scope", read, "tse", TierRead, targetOutOfScope, "outside the capability's scope"},
		{"an empty target", read, "tse", TierRead, "", "not a well-formed scope"},
		{"a tier above the grant's", read, "tse", TierUnattended, targetInScope, "not the grant's tier"},
		{"an unknown tier", read, "tse", Tier("admin"), targetInScope, "not a known tier"},
		{"another profile", read, "cluster-agent", TierRead, targetInScope, "minted for another profile"},
		{"no profile in the request", read, "", TierRead, targetInScope, "not a DNS label"},
		{"a profile that is not a DNS label", read, "TSE.*", TierRead, targetInScope, "not a DNS label"},
		{"a grant minted for no profile (Validate refuses such an entry; this is the backstop)", profileGrant(TierRead, ""), "tse", TierRead, targetInScope, "not minted for a profile"},
		{"a tier whose set lacks profile.run", Entry{Tier: TierPlatform, Scope: profileGrantScope, Delegate: podA, Profile: "tse"}, "tse", TierPlatform, targetInScope, "does not permit the verb"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := PermitsProfile(tc.e, tc.profile, tc.tier, tc.target, nil, RunClaims{})
			if tc.refuse == "" {
				if err != nil {
					t.Fatalf("refused: %v", err)
				}
				return
			}
			mustRefuse(t, err, tc.refuse)
		})
	}
}

// The new tiers hold no write verb and do not nest with the original three:
// a grant at one of them never narrows to, or from, a developer-team chain.
func TestTheProfileTiers(t *testing.T) {
	for _, tier := range []Tier{TierRead, TierUnattended} {
		for _, v := range []Verb{VerbClusterMutate, VerbTopicPublishShared, VerbFleetRead, VerbTaskDelegate} {
			if tierVerbs[tier].has(v) {
				t.Errorf("tier %q holds %q; profile tiers propose, they do not write or delegate", tier, v)
			}
		}
	}
	if tierVerbs[TierUnattended].has(VerbTaskExecute) {
		t.Error("unattended holds task.execute; it only starts profile tasks")
	}
	if err := Narrows(Entry{Tier: TierPlatform, Scope: "project/P"}, Entry{Tier: TierRead, Scope: "project/P"}); err == nil {
		t.Error("a platform parent narrowed to read, but read holds profile.run and platform does not")
	}
	// Unattended's set is inside read's, but a human's read grant must never
	// become a trigger's unattended one: profile tiers narrow only to
	// themselves.
	err := Narrows(Entry{Tier: TierRead, Scope: "project/P", Profile: "tse"}, Entry{Tier: TierUnattended, Scope: "project/P", Profile: "tse"})
	mustRefuse(t, err, "a profile tier narrows only to itself")
	if err := Narrows(Entry{Tier: TierRead, Scope: "project/P", Profile: "tse"}, Entry{Tier: TierRead, Scope: targetInScope, Profile: "tse"}); err != nil {
		t.Errorf("read → read with a narrower scope should narrow: %v", err)
	}
}

func TestAProfileOnlyNarrows(t *testing.T) {
	parent := Entry{Tier: TierRead, Scope: "project/P", Profile: "tse"}
	for _, tc := range []struct {
		name  string
		child Entry
		ok    bool
	}{
		{"keeps the profile", Entry{Tier: TierRead, Scope: "project/P", Profile: "tse"}, true},
		{"drops it", Entry{Tier: TierRead, Scope: "project/P"}, false},
		{"changes it", Entry{Tier: TierRead, Scope: "project/P", Profile: "other"}, false},
	} {
		err := Narrows(parent, tc.child)
		if (err == nil) != tc.ok {
			t.Errorf("%s: Narrows = %v, want ok=%v", tc.name, err, tc.ok)
		}
		if !tc.ok {
			mustRefuse(t, err, "changes or drops the parent's profile")
		}
	}
	// A parent with no profile cannot hand one down: the first hop would be
	// choosing which profile its chain may run.
	mustRefuse(t, Narrows(Entry{Tier: TierRead, Scope: "project/P"}, parent), "changes or drops the parent's profile")
}

func TestAnEntrysProfileMustBeADNSLabel(t *testing.T) {
	for _, bad := range []string{"TSE", "tse.prod", "-tse", "tse-", "t*", strings.Repeat("a", 64)} {
		e := Entry{Tier: TierRead, Scope: "project/P", Delegate: podA, Profile: bad}
		mustRefuse(t, e.Validate(), "not a DNS label")
	}
	if err := (Entry{Tier: TierRead, Scope: "project/P", Delegate: podA, Profile: "tse-2"}).Validate(); err != nil {
		t.Errorf("a DNS-label profile should validate: %v", err)
	}
}

// Over the wire, through the walk: the dispatcher asks profile.run with
// CheckProfileRun and gets the verdict PermitsProfile gives.
func TestTheVerifierAnswersProfileRun(t *testing.T) {
	s := newStore()
	root := s.write(t, rootKey(t, gwTask), profileGrant(TierRead, "tse"))
	nc := serveVerifier(t, s)
	c := clientAs(t, nc, podA)
	ctx := context.Background()

	if err := c.CheckProfileRun(ctx, root, "tse", TierRead, targetInScope, nil); err != nil {
		t.Fatalf("the grant's own profile at its tier for an in-scope target should be permitted: %v", err)
	}
	mustRefuse(t, c.CheckProfileRun(ctx, root, "cluster-agent", TierRead, targetInScope, nil), "minted for another profile")
	mustRefuse(t, c.CheckProfileRun(ctx, root, "tse", TierUnattended, targetInScope, nil), "not the grant's tier")
	mustRefuse(t, c.CheckProfileRun(ctx, root, "tse", TierRead, targetOutOfScope, nil), "outside the capability's scope")
	mustRefuse(t, c.CheckProfileRun(ctx, root, "tse", TierRead, installScope, nil), "outside the capability's scope")
	// Another principal asking about the same grant gets the walk's single answer.
	mustRefuse(t, clientAs(t, nc, podEvil).CheckProfileRun(ctx, root, "tse", TierRead, targetInScope, nil), WalkRefused)
}

// A profile and tier on any other verb are refused rather than ignored, so a
// caller can never believe a field was checked when it was not.
func TestProfileFieldsOnAnotherVerbAreRefused(t *testing.T) {
	s := newStore()
	root := s.write(t, rootKey(t, gwTask), profileGrant(TierRead, "tse"))
	nc := serveVerifier(t, s)
	for _, req := range []Request{
		{Ref: root, Verb: VerbTaskExecute, Resource: targetInScope, Profile: "tse"},
		{Ref: root, Verb: VerbTaskExecute, Resource: targetInScope, Tier: TierRead},
	} {
		body, err := json.Marshal(req)
		if err != nil {
			t.Fatal(err)
		}
		got := rawAsk(t, nc, podA, body)
		if got.Allowed || !strings.Contains(got.Reason, "only read for profile.run") {
			t.Errorf("%+v: got %+v, want a refusal naming profile.run", req, got)
		}
	}
	// Control: the same grant permits task.execute when the fields are absent.
	if err := clientAs(t, nc, podA).Check(context.Background(), root, VerbTaskExecute, targetInScope); err != nil {
		t.Fatalf("task.execute without profile fields should be permitted at read: %v", err)
	}
}

// A profile tier always names its profile, and only profile tiers may. This is
// also what keeps A2A_AUTHORITY_TIER=read from booting a gateway that would
// mint profile-less read roots: its ceiling check runs Entry.Validate.
func TestAProfileIsSetExactlyAtAProfileTier(t *testing.T) {
	for _, tier := range []Tier{TierRead, TierUnattended} {
		mustRefuse(t, Entry{Tier: tier, Scope: "project/P", Delegate: podA}.Validate(), "names no profile")
	}
	for _, tier := range []Tier{TierDeveloperTeam, TierClusterAdmin, TierPlatform} {
		mustRefuse(t, Entry{Tier: tier, Scope: "project/P", Delegate: podA, Profile: "tse"}.Validate(), "not a profile tier")
		if err := (Entry{Tier: tier, Scope: "project/P", Delegate: podA}).Validate(); err != nil {
			t.Errorf("%s with no profile should validate: %v", tier, err)
		}
	}
}

// The scenario the adversarial pass ran end to end: a read root for "tse", and
// a hop that relabels it unattended. The hop is refused at the walk, so the
// verifier never gets as far as comparing tiers.
func TestAHopCannotRelabelReadAsUnattended(t *testing.T) {
	s := newStore()
	root := s.write(t, rootKey(t, gwTask), profileGrant(TierRead, "tse"))
	hop := s.write(t, hopKey(t, podA, 0), Entry{Tier: TierUnattended, Scope: profileGrantScope, Delegate: podB, Profile: "tse", Parent: &root})
	nc := serveVerifier(t, s)
	mustRefuse(t, clientAs(t, nc, podB).CheckProfileRun(context.Background(), hop, "tse", TierUnattended, targetInScope, nil), WalkRefused)
}

// A hop under a profile-less read root cannot pick a profile, and the root
// itself does not validate.
func TestAHopCannotChooseAProfile(t *testing.T) {
	s := newStore()
	root := s.write(t, rootKey(t, gwTask), Entry{Tier: TierRead, Scope: profileGrantScope, Delegate: podA})
	hop := s.write(t, hopKey(t, podA, 0), Entry{Tier: TierRead, Scope: profileGrantScope, Delegate: podB, Profile: "anything", Parent: &root})
	nc := serveVerifier(t, s)
	mustRefuse(t, clientAs(t, nc, podB).CheckProfileRun(context.Background(), hop, "anything", TierRead, targetInScope, nil), WalkRefused)
}

// TestAnAllowedProfileRunSaysItCheckedTheRunClaims: on the wire, an allowed
// profile.run says the run claims were compared with the grant's
// (RunClaimsChecked), and an allowed answer to another verb doesn't, so a
// caller minting the claims can tell this verifier from an older one.
func TestAnAllowedProfileRunSaysItCheckedTheRunClaims(t *testing.T) {
	s := newStore()
	root := s.write(t, rootKey(t, gwTask), profileGrant(TierRead, "tse"))
	svc := &Service{Resolver: resolver(s)}
	ctx := context.Background()
	subject, err := VerifySubject(podA)
	if err != nil {
		t.Fatal(err)
	}
	ask := func(req Request) Response {
		b, err := json.Marshal(req)
		if err != nil {
			t.Fatal(err)
		}
		return svc.Answer(ctx, subject, b)
	}
	run := ask(Request{Ref: root, Verb: VerbProfileRun, Resource: targetInScope, Profile: "tse", Tier: TierRead})
	if !run.Allowed || !run.RunClaimsChecked {
		t.Fatalf("an allowed profile.run = %+v, want allowed with the claims checked", run)
	}
	exec := ask(Request{Ref: root, Verb: VerbTaskExecute, Resource: targetInScope})
	if !exec.Allowed || exec.RunClaimsChecked {
		t.Fatalf("an allowed task.execute = %+v, want allowed without the claims flag", exec)
	}
	refused := ask(Request{Ref: root, Verb: VerbProfileRun, Resource: targetInScope, Profile: "cluster-agent", Tier: TierRead})
	if refused.Allowed || refused.RunClaimsChecked {
		t.Fatalf("a refused profile.run = %+v, want neither", refused)
	}
}

// IsProject is project/<id> and nothing below or beside it (#6667).
func TestAProjectScopeIsExactlyAProject(t *testing.T) {
	for s, want := range map[Scope]bool{
		"project/P":                      true,
		"project/P/location/L":           false,
		"project/P/location/L/cluster/C": false,
		"namespace/kubeagents-system":    false,
		"project/":                       false,
		"project":                        false,
		"":                               false,
	} {
		if got := s.IsProject(); got != want {
			t.Errorf("Scope(%q).IsProject() = %v, want %v", s, got, want)
		}
	}
}

// HasNamespace is a namespace pair after the first pair of a scope (#3009).
// The install's own scope and a name that is the word "namespace" are not one.
func TestAScopeNamesANamespaceBelowAnotherResource(t *testing.T) {
	for s, want := range map[Scope]bool{
		"project/P/location/L/cluster/C/namespace/N":       true,
		"project/P/location/L/cluster/C/namespace/N/pod/x": true,
		"project/P/cluster/C/namespace/N":                  true,
		"project/P/location/L/cluster/C":                   false,
		"project/P/location/L/cluster/C/namespace":         false,
		"project/P/location/L/cluster/namespace":           false,
		"project/namespace/location/L":                     false,
		"project/P/location/namespace/cluster/C":           false,
		"project/P/cluster/C/ns/N":                         false,
		"project/P/location/L/cluster/C/ns/N":              false,
		"project/P/location/L/cluster/C/Namespace/N":       false,
		"project/P/location/L/cluster/C/namespaces/N":      false,
		"namespace/kubeagents-system":                      false,
		"namespace/-":                                      false,
		"":                                                 false,
	} {
		if got := s.HasNamespace(); got != want {
			t.Errorf("Scope(%q).HasNamespace() = %v, want %v", s, got, want)
		}
	}
}
