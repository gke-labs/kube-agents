package gateway

import (
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

func TestParseTierMembership(t *testing.T) {
	got, err := parseTierMembership(" gchat:a@x.com=oncall, slack:U2=read ,,a2a-google:a@x.com=oncall, a2a-entra:1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d=oncall, teams:1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d=oncall")
	if err != nil || len(got) != 5 || got[4].Backend != teamsBackend || got[0] != (TierMember{Backend: "gchat", User: "a@x.com", Tier: "oncall"}) || got[3].Backend != a2aEntraBackend {
		t.Fatalf("parse = %+v, %v", got, err)
	}
	for _, bad := range []string{"gchat:u", "gchat=read", "teams:1A2B3C4D-5E6F-4A7B-8C9D-0E1F2A3B4C5D=read,teams:1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d=oncall", "gchat:a=b=oncall", "console:alice bob=read", "console:al\x01ice=read", "console:alice\u00a0=read", "console:alice=read,console:alice=oncall", "a2a:svc=read", "gchat:u=on.call", "gchat:u=read,gchat:u=oncall", "gchat:Alice=read,gchat:alice=oncall", "gchat:=read", "a2a-entra:1A2B3C4D-5E6F-4A7B-8C9D-0E1F2A3B4C5D=read,a2a-entra:1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d=oncall"} {
		if _, err := parseTierMembership(bad); err == nil {
			t.Errorf("parse(%q) accepted a bad list", bad)
		}
	}
	if got, err := parseTierMembership(""); err != nil || len(got) != 0 {
		t.Errorf("an empty list: %+v, %v", got, err)
	}
}

// tierGateway is a gateway with the oncall and nightly tiers loaded, alice
// on gchat mapped to oncall, carol to nightly (unattended) and dave to a tier
// nothing defines; everyone else is read.
func tierGateway(t *testing.T) (*Gateway, TaskRequester, TaskRequester, TaskRequester, TaskRequester, TaskRequester) {
	t.Helper()
	t.Cleanup(func() { capability.LoadTiers(nil) })
	capability.LoadTiers([]capability.TierDefinition{{Name: "oncall", Mode: capability.TierModeInteractive}, {Name: "nightly", Mode: capability.TierModeUnattended}})
	ps := NewPseudonymizer([]byte("salt"))
	members := []TierMember{{"gchat", "alice", "oncall"}, {"gchat", "carol", "nightly"}, {"gchat", "dave", "ghost"}}
	g := &Gateway{cfg: &Config{AuthorityTier: capability.TierDeveloperTeam}, tierMembers: buildTierMembers(members, ps, ""), log: slog.New(slog.DiscardHandler)}
	who := func(backend, id string) TaskRequester {
		return TaskRequester{Backend: backend, Subject: requesterSubject(ps, backend, id)}
	}
	return g, who("gchat", "alice"), who("gchat", "bob"), who("gchat", "carol"), who("gchat", "dave"), TaskRequester{Backend: consoleBackend, Subject: "console"}
}

func tierRefusal(t *testing.T, err error) string {
	t.Helper()
	var r errRefused
	if !errors.As(err, &r) {
		t.Fatalf("err %v, want a refusal notice", err)
	}
	return r.notice
}

// Tier 2c (#3659): an author's tier is the membership's, else read; a thread
// runs at its authors' common tier and is refused when they differ; an
// undefined or unattended tier is refused, never widened to read.
func TestTierForMapsAuthorsToOneTier(t *testing.T) {
	g, alice, bob, carol, dave, console := tierGateway(t)
	for name, tc := range map[string]struct {
		authors []TaskRequester
		want    capability.Tier
		refuse  string
	}{
		"unlisted is read":              {[]TaskRequester{bob}, capability.TierRead, ""},
		"listed runs at its tier":       {[]TaskRequester{alice}, "oncall", ""},
		"the console is read":           {[]TaskRequester{console}, capability.TierRead, ""},
		"same tier together":            {[]TaskRequester{bob, console}, capability.TierRead, ""},
		"different tiers are refused":   {[]TaskRequester{alice, bob}, "", "different tiers (oncall, read)"},
		"an unattended tier is refused": {[]TaskRequester{carol}, "", "tier nightly isn't defined"},
		"an undefined tier is refused":  {[]TaskRequester{dave}, "", "tier ghost isn't defined"},
		"no identity is refused":        {[]TaskRequester{{Backend: "gchat"}}, "", ""},
	} {
		t.Run(name, func(t *testing.T) {
			got, err := g.tierFor(tc.authors, false)
			if tc.want != "" {
				if err != nil || got != tc.want {
					t.Fatalf("tierFor = %q, %v; want %q", got, err, tc.want)
				}
				return
			}
			notice := tierRefusal(t, err)
			if tc.refuse != "" && !strings.Contains(notice, tc.refuse) {
				t.Errorf("notice %q, want it to say %q", notice, tc.refuse)
			}
		})
	}
}

// The ceiling: a tier carrying a verb the install's AuthorityTier lacks,
// profile.run aside, is refused; the log names the verb, the room doesn't.
func TestTierForHoldsTheCeiling(t *testing.T) {
	g, alice, _, _, _, _ := tierGateway(t)
	if _, err := g.tierFor([]TaskRequester{alice}, false); err != nil {
		t.Fatalf("oncall under developer-team: %v", err)
	}
	var logs strings.Builder
	g.log = slog.New(slog.NewTextHandler(&logs, nil))
	g.cfg.AuthorityTier = capability.TierUnattended // holds profile.run alone
	notice := tierRefusal(t, func() error { _, err := g.tierFor([]TaskRequester{alice}, false); return err }())
	if want := fmt.Sprintf(noticeProfileTierCeiling, "oncall"); notice != want {
		t.Errorf("notice %q, want %q", notice, want)
	}
	if !strings.Contains(logs.String(), "task.execute") {
		t.Errorf("the log doesn't name the verb beyond the ceiling: %s", logs.String())
	}
}

// An author list that overflowed is refused once any membership exists, and
// passes when there is none (everyone is read then).
func TestTierForRefusesAnUnknownAuthorListWithMembership(t *testing.T) {
	g, _, bob, _, _, _ := tierGateway(t)
	if !strings.Contains(tierRefusal(t, func() error { _, err := g.tierFor([]TaskRequester{bob}, true); return err }()), "too many people") {
		t.Error("an overflowed author list with membership wasn't refused")
	}
	g.tierMembers = nil
	if tier, err := g.tierFor([]TaskRequester{bob}, true); err != nil || tier != capability.TierRead {
		t.Errorf("no membership: %q, %v; want read", tier, err)
	}
}

// A member is keyed as their turns are: a Google Chat email case-blind, an
// a2a-google email as the door's caller for it (a2aGoogleCaller), and an
// a2a-entra object id as the door's caller for it (a2aEntraCaller), and a
// Teams object id bare and case-blind.
func TestTierMembersAreKeyedAsTheirTurns(t *testing.T) {
	ps := NewPseudonymizer([]byte("salt"))
	got := buildTierMembers([]TierMember{{gchatBackend, "Alice@X.com", "oncall"}, {a2aGoogleBackend, "bob@x.com", "oncall"}, {a2aEntraBackend, entraTestObjectID, "oncall"}, {teamsBackend, strings.ToUpper(entraTestObjectID), "oncall"}}, ps, "")
	for _, r := range []TaskRequester{
		{Backend: teamsBackend, Subject: requesterSubject(ps, teamsBackend, entraTestObjectID)},
		{Backend: gchatBackend, Subject: requesterSubject(ps, gchatBackend, "alice@x.com")},
		{Backend: a2aGoogleBackend, Subject: requesterSubject(ps, a2aGoogleBackend, a2aGoogleCaller("bob@x.com"))},
		{Backend: a2aEntraBackend, Subject: requesterSubject(ps, a2aEntraBackend, a2aEntraCaller(entraTestObjectID))},
	} {
		if got[r] != "oncall" {
			t.Errorf("%s's turn doesn't find its member: %v", r.Backend, got)
		}
	}
}

// A console entry names a verified person by the login token's subject, and
// is keyed as a verified console turn carries it: under the issuer of the
// gateway's own login check (#9346). With no check, it's left out.
func TestAConsoleMemberIsKeyedUnderTheLoginChecksIssuer(t *testing.T) {
	got, err := parseTierMembership("console:alice=oncall")
	if err != nil || len(got) != 1 || got[0] != (TierMember{Backend: consoleBackend, User: "alice", Tier: "oncall"}) {
		t.Fatalf("parse = %+v, %v", got, err)
	}
	ps := NewPseudonymizer([]byte("salt"))
	if keyed := buildTierMembers(got, ps, ""); len(keyed) != 0 {
		t.Fatalf("with no login check, console members are keyed: %v", keyed)
	}
}

// On the console, only a verified person an entry names gets a tier: the
// same subject from another issuer is someone else, and the shared console
// principal, an unverified frame's, is read whatever is listed. With no
// console members at all, every console turn is read.
func TestOnlyAListedVerifiedConsolePersonGetsATier(t *testing.T) {
	ps := NewPseudonymizer([]byte("salt"))
	person := func(issuer, sub string) TaskRequester {
		return TaskRequester{Backend: consoleBackend, Subject: requesterSubject(ps, consoleBackend, consolePersonPrefix+consolePersonID(issuer, sub))}
	}
	shared := TaskRequester{Backend: consoleBackend, Subject: requesterSubject(ps, consoleBackend, consoleAuthor)}
	const iss = "https://login.example.com"

	none := &Gateway{tierMembers: buildTierMembers(nil, ps, iss)}
	for _, r := range []TaskRequester{person(iss, "alice"), shared} {
		if got := none.tierOf(r); got != capability.TierRead {
			t.Errorf("with no console members, %+v is %s, want read", r, got)
		}
	}

	g := &Gateway{tierMembers: buildTierMembers([]TierMember{{consoleBackend, "alice", "oncall"}}, ps, iss)}
	for name, c := range map[string]struct {
		r    TaskRequester
		want capability.Tier
	}{
		"the listed person":              {person(iss, "alice"), "oncall"},
		"an unlisted person":             {person(iss, "bob"), capability.TierRead},
		"the same subject, other issuer": {person("https://other.example.com", "alice"), capability.TierRead},
		"the shared console principal":   {shared, capability.TierRead},
		"a chat person named alice":      {TaskRequester{Backend: gchatBackend, Subject: requesterSubject(ps, gchatBackend, "alice")}, capability.TierRead},
	} {
		if got := g.tierOf(c.r); got != c.want {
			t.Errorf("%s: tier %s, want %s", name, got, c.want)
		}
	}
}

// A Teams person's tier comes from the membership alone (#10368): a listed
// object id runs at its tier, an unlisted one at read, a thread with both is
// refused, and neither the same person's a2a-entra entry nor a turn
// attributed to another id (a Bot Framework user id) gives a Teams turn a
// tier.
func TestTierForATeamsAuthor(t *testing.T) {
	t.Cleanup(func() { capability.LoadTiers(nil) })
	capability.LoadTiers([]capability.TierDefinition{{Name: "oncall", Mode: capability.TierModeInteractive}})
	const otherObjectID = "9f8e7d6c-5b4a-4c3d-8e2f-1a0b9c8d7e6f"
	ps := NewPseudonymizer([]byte("salt"))
	members := []TierMember{{teamsBackend, entraTestObjectID, "oncall"}, {a2aEntraBackend, otherObjectID, "oncall"}}
	g := &Gateway{cfg: &Config{AuthorityTier: capability.TierDeveloperTeam}, tierMembers: buildTierMembers(members, ps, ""), log: slog.New(slog.DiscardHandler)}
	who := func(id string) TaskRequester {
		return TaskRequester{Backend: teamsBackend, Subject: requesterSubject(ps, teamsBackend, id)}
	}
	listed, unlisted := who(strings.ToUpper(entraTestObjectID)), who("0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d")
	if got, err := g.tierFor([]TaskRequester{listed}, false); err != nil || got != "oncall" {
		t.Errorf("a listed Teams person: %q, %v; want oncall", got, err)
	}
	for name, r := range map[string]TaskRequester{
		"an unlisted Teams person":             unlisted,
		"a person listed on a2a-entra only":    who(otherObjectID),
		"a turn under a Bot Framework user id": who("29:1AbCdEfGhIjK"),
	} {
		if got, err := g.tierFor([]TaskRequester{r}, false); err != nil || got != capability.TierRead {
			t.Errorf("%s: %q, %v; want read", name, got, err)
		}
	}
	_, err := g.tierFor([]TaskRequester{listed, unlisted}, false)
	if notice := tierRefusal(t, err); !strings.Contains(notice, "different tiers (oncall, read)") {
		t.Errorf("a Teams thread at two tiers: notice %q", notice)
	}
}

// A Teams activity's sender reaches the membership under the id the adapter
// attributes the turn to (authorForLocked, #10368): a member listed by object
// id runs at the listed tier while the allowlist is open or names the object
// id, and at read when the allowlist names the Bot Framework user id or the
// activity carries no object id, since the turn is then under that id.
func TestTierOfATeamsActivityAuthorFollowsTheAllowlist(t *testing.T) {
	t.Cleanup(func() { capability.LoadTiers(nil) })
	capability.LoadTiers([]capability.TierDefinition{{Name: "oncall", Mode: capability.TierModeInteractive}})
	const botFrameworkID = "29:1abc" // testTeamsActivity's from.id
	ps := NewPseudonymizer([]byte("salt"))
	members, err := parseTierMembership("teams:" + testTeamsUser + "=oncall")
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	g := &Gateway{cfg: &Config{AuthorityTier: capability.TierDeveloperTeam}, tierMembers: buildTierMembers(members, ps, ""), log: slog.New(slog.DiscardHandler)}
	for name, tc := range map[string]struct {
		allowed    []string
		allowAll   bool
		noObjectID bool
		wantAuthor string
		want       capability.Tier
	}{
		"open allowlist":                       {nil, true, false, testTeamsUser, "oncall"},
		"allowlist names the object id":        {[]string{strings.ToUpper(testTeamsUser)}, false, false, testTeamsUser, "oncall"},
		"allowlist names the Bot Framework id": {[]string{botFrameworkID}, false, false, botFrameworkID, capability.TierRead},
		"activity with no object id":           {nil, true, true, botFrameworkID, capability.TierRead},
	} {
		t.Run(name, func(t *testing.T) {
			m := testTeamsActivity("m1", "<at>Kage</at> hello")
			if tc.noObjectID {
				delete(m["from"].(map[string]any), "aadObjectId")
			}
			act := decodeTeamsActivity(t, m)
			a := &TeamsAdapter{}
			a.SetAllowedUsers(tc.allowed, tc.allowAll)
			a.mu.Lock()
			author := a.authorForLocked(act.From.AadObjectID, act.From.ID)
			a.mu.Unlock()
			if author != tc.wantAuthor {
				t.Fatalf("the turn is attributed to %q, want %q", author, tc.wantAuthor)
			}
			r := TaskRequester{Backend: teamsBackend, Subject: requesterSubject(ps, teamsBackend, author)}
			if got := g.tierOf(r); got != tc.want {
				t.Errorf("tierOf = %q, want %q", got, tc.want)
			}
			if got, err := g.tierFor([]TaskRequester{r}, false); err != nil || got != tc.want {
				t.Errorf("tierFor = %q, %v; want %q", got, err, tc.want)
			}
		})
	}
}
