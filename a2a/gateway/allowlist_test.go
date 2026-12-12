package gateway

import (
	"os"
	"strings"
	"testing"
)

var allowlistTestPS = NewPseudonymizer([]byte("test-salt"))

// subjectOf is what a history entry stores for an author on backend.
func subjectOf(backend, authorID string) string {
	return requesterSubject(allowlistTestPS, backend, authorID)
}

func TestTargetAllowsTable(t *testing.T) {
	cfg := &Config{TargetAllowedUsers: map[string]map[string][]string{
		"platform": {
			gchatBackend: {"Alice@Example.com"},
			slackBackend: {"U0ABC"},
		},
	}}
	g := &Gateway{cfg: cfg, targetAllowed: buildTargetAllowed(cfg, allowlistTestPS)}
	for _, tc := range []struct {
		target, backend, author string
		want                    bool
	}{
		{"platform", gchatBackend, "alice@example.com", true}, // email, case-insensitive
		{"platform", gchatBackend, "ALICE@EXAMPLE.COM", true},
		{"platform", gchatBackend, " alice@example.com ", true}, // and trimmed
		{"platform", gchatBackend, "bob@example.com", false},
		{"platform", slackBackend, "U0ABC", true},
		{"platform", slackBackend, "u0abc", false}, // member id, exact
		{"platform", slackBackend, "", false},      // a blank subject is never a member
		{"platform", discordBackend, "1001", true}, // no list for the backend: ingress is the gate
		{"platform", injectBackend, "devops-bench", true},
		{"other", gchatBackend, "bob@example.com", true}, // no list for the target
	} {
		if got := g.targetAllows(tc.target, tc.backend, subjectOf(tc.backend, tc.author)); got != tc.want {
			t.Errorf("targetAllows(%q,%q,%q) = %v, want %v", tc.target, tc.backend, tc.author, got, tc.want)
		}
	}
}

// TestAnUnsetListIsNoList: no list for the (target, backend) pair leaves the
// ingress allowlist as the only gate.
func TestAnUnsetListIsNoList(t *testing.T) {
	cfg := &Config{TargetAllowedUsers: map[string]map[string][]string{"platform": {slackBackend: {"U0ABC"}}}}
	g := &Gateway{cfg: cfg, targetAllowed: buildTargetAllowed(cfg, allowlistTestPS)}
	if !g.targetAllows("platform", gchatBackend, subjectOf(gchatBackend, "anyone@example.com")) {
		t.Fatal("a backend with no list refused a requester; no list must read as all authenticated users")
	}
}

// TestABlankListIsNobody: a list that is present but blank after trimming
// admits nobody, the rule #2207 set for the Chat ingress list. The operator
// renders the var empty for a CR list of blanks so this reaches the gateway.
func TestABlankListIsNobody(t *testing.T) {
	cfg := &Config{TargetAllowedUsers: map[string]map[string][]string{"platform": {gchatBackend: {" ", ""}, slackBackend: nil}}}
	g := &Gateway{cfg: cfg, targetAllowed: buildTargetAllowed(cfg, allowlistTestPS)}
	if g.targetAllows("platform", gchatBackend, subjectOf(gchatBackend, "anyone@example.com")) {
		t.Fatal("a list of blanks admitted a requester; a present blank list must admit nobody")
	}
	if g.targetAllows("platform", slackBackend, subjectOf(slackBackend, "U0ABC")) {
		t.Fatal("an empty present list admitted a requester")
	}
}

// TestTargetAllowedHoldsNoPlaintext: the compiled lists compare against the
// pseudonym the KV stores, so they hold pseudonyms too, and the raw id is not
// a member even though it is the configured string.
func TestTargetAllowedHoldsNoPlaintext(t *testing.T) {
	cfg := &Config{TargetAllowedUsers: map[string]map[string][]string{
		"platform": {gchatBackend: {"Alice@Example.com"}, slackBackend: {"U0ABC"}},
	}}
	g := &Gateway{cfg: cfg, targetAllowed: buildTargetAllowed(cfg, allowlistTestPS)}
	for backend, set := range g.targetAllowed["platform"] {
		for entry := range set {
			if !strings.HasPrefix(entry, "hmac:") {
				t.Errorf("%s list holds %q, want only pseudonyms", backend, entry)
			}
		}
	}
	if g.targetAllows("platform", slackBackend, "U0ABC") {
		t.Error("a raw member id matched the hashed list; targetAllows must take the stored subject")
	}
}

func TestTargetAllowedUsersParseFromEnv(t *testing.T) {
	setBaseEnv(t) // the shared FromEnv environment from config_test.go
	t.Setenv(EnvTargetAllowedUsersGchat, " Alice@Example.com, bob@example.com ,")
	t.Setenv(EnvTargetAllowedUsersSlack, "U0ABC,,U0DEF")
	t.Setenv(EnvTargetAllowedUsersTeams, " 05E62547-5ee7-41be-9639-155d9212be8f ,29:1abc")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	got := cfg.TargetAllowedUsers["platform"]
	if len(got[gchatBackend]) != 2 || got[gchatBackend][0] != "Alice@Example.com" {
		t.Fatalf("gchat list = %v", got[gchatBackend])
	}
	if len(got[slackBackend]) != 2 || got[slackBackend][1] != "U0DEF" {
		t.Fatalf("slack list = %v", got[slackBackend])
	}
	if len(got[teamsBackend]) != 2 || got[teamsBackend][0] != "05E62547-5ee7-41be-9639-155d9212be8f" || got[teamsBackend][1] != "29:1abc" {
		t.Fatalf("teams list = %v", got[teamsBackend])
	}
	// Set but empty is a list that admits nobody: the operator renders it
	// for a CR list of blanks.
	t.Setenv(EnvTargetAllowedUsersGchat, " , ")
	t.Setenv(EnvTargetAllowedUsersSlack, "")
	t.Setenv(EnvTargetAllowedUsersTeams, "")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	lists, ok := cfg.TargetAllowedUsers["platform"]
	if !ok || len(lists) != 3 {
		t.Fatalf("set-but-empty env parsed as no lists: %v", lists)
	}
	for _, backend := range []string{gchatBackend, slackBackend, teamsBackend} {
		if l, present := lists[backend]; !present || len(l) != 0 {
			t.Fatalf("%s list = %v (present=%v), want present and empty", backend, l, present)
		}
	}
	// Unset is no list.
	os.Unsetenv(EnvTargetAllowedUsersGchat)
	os.Unsetenv(EnvTargetAllowedUsersSlack)
	os.Unsetenv(EnvTargetAllowedUsersTeams)
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if lists := cfg.TargetAllowedUsers["platform"]; len(lists) != 0 {
		t.Fatalf("unset env parsed as lists: %v", lists)
	}
}

// TestTeamsTargetSubjectsAreLowercased: a Teams requester's subject is the id
// lowercased, as its ingress list is compared, so a list entry in any case
// admits the same person, and a Teams requester on no list is allowed as the
// absent-list rule says.
func TestTeamsTargetSubjectsAreLowercased(t *testing.T) {
	ps := NewPseudonymizer([]byte("salt"))
	cfg := &Config{TargetAllowedUsers: map[string]map[string][]string{"platform": {teamsBackend: {"05E62547-5EE7-41BE-9639-155D9212BE8F"}}}}
	g := &Gateway{targetAllowed: buildTargetAllowed(cfg, ps)}
	if !g.targetAllows("platform", teamsBackend, requesterSubject(ps, teamsBackend, "05e62547-5ee7-41be-9639-155d9212be8f")) {
		t.Fatal("a listed object id in another case was refused")
	}
	if g.targetAllows("platform", teamsBackend, requesterSubject(ps, teamsBackend, "29:someone-else")) {
		t.Fatal("an unlisted Teams requester was allowed under a list")
	}
}

// TestTheDoorsListsParseFromEnv: each door class's list is read from its own
// variable, set (even set empty) is a list, and unset is none, which the door
// reads as nobody (doorRefusal).
func TestTheDoorsListsParseFromEnv(t *testing.T) {
	setBaseEnv(t)
	t.Setenv(EnvTargetAllowedUsersA2A, " external-agent ,,bench")
	t.Setenv(EnvTargetAllowedUsersA2AGoogle, "Dev@Example.com")
	t.Setenv(EnvTargetAllowedUsersA2AEntra, "")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	got := cfg.DoorDelegateAllowedUsers
	if l := got[a2aBackend]; len(l) != 2 || l[0] != "external-agent" || l[1] != "bench" {
		t.Fatalf("a2a list = %v", l)
	}
	if l := got[a2aGoogleBackend]; len(l) != 1 || l[0] != "Dev@Example.com" {
		t.Fatalf("a2a-google list = %v", l)
	}
	if l, present := got[a2aEntraBackend]; !present || len(l) != 0 {
		t.Fatalf("a2a-entra list = %v (present=%v), want present and empty", l, present)
	}
	if _, present := cfg.TargetAllowedUsers[targetPlatform]; present {
		t.Fatalf("the door's lists leaked into the platform target's: %v", cfg.TargetAllowedUsers)
	}
	os.Unsetenv(EnvTargetAllowedUsersA2A)
	os.Unsetenv(EnvTargetAllowedUsersA2AGoogle)
	os.Unsetenv(EnvTargetAllowedUsersA2AEntra)
	cfg, err = FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if len(cfg.DoorDelegateAllowedUsers) != 0 {
		t.Fatalf("unset env parsed as door lists: %v", cfg.DoorDelegateAllowedUsers)
	}
}

// TestTheDoorsRuleTable: the door's rule by class and list, for every
// target alike. No list is nobody under the door's own rule; a list that
// doesn't name the person is nobody under the caller's rule; chat backends
// and the inject door never fall under it.
func TestTheDoorsRuleTable(t *testing.T) {
	cfg := &Config{DoorDelegateAllowedUsers: map[string][]string{
		a2aBackend:       {"external-agent"},
		a2aGoogleBackend: {" dev@example.com "},
		a2aEntraBackend:  {" ", ""},
	}}
	g := &Gateway{cfg: cfg, doorDelegators: buildDoorDelegators(cfg, allowlistTestPS)}
	const caller = "rule-under-test"
	for _, tc := range []struct {
		backend, author, want string
	}{
		{a2aBackend, "external-agent", ""},
		{a2aBackend, "bench", caller},
		{a2aBackend, "", caller}, // a blank subject is never a member
		{a2aGoogleBackend, a2aGoogleCaller("dev@example.com"), ""},
		{a2aGoogleBackend, "dev@example.com", caller},                                     // unwrapped: not how the door stamps it
		{a2aEntraBackend, a2aEntraCaller("1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"), caller}, // a list of blanks
		{discordBackend, "1001", ""},
		{injectBackend, "devops-bench", ""},
	} {
		subject := ""
		if tc.author != "" {
			subject = subjectOf(tc.backend, tc.author)
		}
		if got := g.doorRefusal(tc.backend, subject, caller); got != tc.want {
			t.Errorf("doorRefusal(%q, %q) = %q, want %q", tc.backend, tc.author, got, tc.want)
		}
	}
	none := &Gateway{cfg: &Config{}}
	for _, b := range []string{a2aBackend, a2aGoogleBackend, a2aEntraBackend} {
		if got := none.doorRefusal(b, subjectOf(b, "anyone"), caller); got != ruleDelegationDoorUnlisted {
			t.Errorf("%s with no list: %q, want %q", b, got, ruleDelegationDoorUnlisted)
		}
	}
}

// TestTheDoorsListsAndTierMembershipKeyOnePersonAlike: a person listed in
// both is matched by both, whatever class: the two key through one function
// (listedSubject), so they can't drift.
func TestTheDoorsListsAndTierMembershipKeyOnePersonAlike(t *testing.T) {
	for _, m := range []TierMember{
		{Backend: a2aGoogleBackend, User: "dev@example.com", Tier: "write"},
		{Backend: a2aEntraBackend, User: "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d", Tier: "write"},
	} {
		tiers := buildTierMembers([]TierMember{m}, allowlistTestPS)
		lists := buildDoorDelegators(&Config{DoorDelegateAllowedUsers: map[string][]string{m.Backend: {m.User}}}, allowlistTestPS)
		for r := range tiers {
			if !lists[m.Backend][r.Subject] {
				t.Errorf("%s %q: tier membership keys %q, the door's list does not", m.Backend, m.User, r.Subject)
			}
		}
		if len(tiers) != 1 || len(lists[m.Backend]) != 1 {
			t.Errorf("%s: %d tier keys and %d list keys, want one each", m.Backend, len(tiers), len(lists[m.Backend]))
		}
	}
}
