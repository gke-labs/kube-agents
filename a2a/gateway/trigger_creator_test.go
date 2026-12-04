package gateway

import (
	"log/slog"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// creatorGateway is a gateway whose four chat backends and inject door are
// armed, each with one listed or mapped person.
func creatorGateway() *Gateway {
	ps := NewPseudonymizer([]byte("salt"))
	injectPM := &PrincipalMap{m: map[string]string{"inject:eval-user": "eval:runner", "inject:staff-user": "user:someone@example.com"}}
	return &Gateway{
		cfg: &Config{GchatRelayURL: "http://relay", SlackBotToken: "xoxb", TeamsRelayURL: "http://teams", DiscordToken: "d", InjectListen: ":8089"},
		ps:  ps, log: slog.New(slog.DiscardHandler),
		gchatAllowed:   map[string]bool{"alice@example.com": true},
		slackAllowed:   map[string]bool{"U0ALICE": true, "U0RESERVED": true},
		teamsAllowed:   map[string]bool{"0a0b0c0d-0000-0000-0000-000000000001": true},
		pm:             &PrincipalMap{m: map[string]string{"112233": "user:dave@example.com", "U0RESERVED": slackMemberPrincipalPrefix + "x"}},
		injectPM:       injectPM,
		injectAudience: injectPM.Section(injectPrincipalPrefix, injectEvalPrincipalPrefix),
	}
}

func creatorOf(g *Gateway, backend, id string) lib.TriggerCreator {
	return lib.TriggerCreator{Backend: backend, Subject: requesterSubject(g.ps, backend, id)}
}

// A creator is accepted exactly when their own turn would pass ingress today:
// listed (or allow-all) on an armed chat backend, mapped on Discord, mapped to
// an eval principal on an armed inject door. Anyone else, and every other
// backend, is creator_unauthorized.
func TestACreatorIsAcceptedOnlyWhereTheirOwnTurnWouldBe(t *testing.T) {
	g := creatorGateway()
	for _, tc := range []struct {
		name    string
		creator func(*Gateway) lib.TriggerCreator
		mutate  func(*Gateway)
		want    bool
	}{
		{"listed on gchat", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, gchatBackend, "alice@example.com") }, nil, true},
		{"listed on gchat, other case", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, gchatBackend, "Alice@Example.com") }, nil, true},
		{"unlisted on gchat", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, gchatBackend, "mallory@example.com") }, nil, false},
		{"gchat allow-all", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, gchatBackend, "mallory@example.com") },
			func(g *Gateway) { g.gchatAllowAll = true }, true},
		{"gchat disarmed", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, gchatBackend, "alice@example.com") },
			func(g *Gateway) { g.cfg.GchatRelayURL = "" }, false},
		{"gchat removed from the list", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, gchatBackend, "alice@example.com") },
			func(g *Gateway) { delete(g.gchatAllowed, "alice@example.com") }, false},
		{"listed on slack", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, slackBackend, "U0ALICE") }, nil, true},
		{"slack ids are exact", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, slackBackend, "u0alice") }, nil, false},
		{"slack map refuses the member", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, slackBackend, "U0RESERVED") }, nil, false},
		{"slack allow-all", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, slackBackend, "U0ANYONE") },
			func(g *Gateway) { g.slackAllowAll = true }, true},
		{"slack allow-all, map refuses the member", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, slackBackend, "U0RESERVED") },
			func(g *Gateway) { g.slackAllowAll = true }, false},
		{"slack disarmed", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, slackBackend, "U0ALICE") },
			func(g *Gateway) { g.cfg.SlackBotToken = "" }, false},
		{"listed on teams", func(g *Gateway) lib.TriggerCreator {
			return creatorOf(g, teamsBackend, "0A0B0C0D-0000-0000-0000-000000000001")
		}, nil, true},
		{"unlisted on teams", func(g *Gateway) lib.TriggerCreator {
			return creatorOf(g, teamsBackend, "0a0b0c0d-0000-0000-0000-000000000099")
		}, nil, false},
		{"teams allow-all", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, teamsBackend, "someone") },
			func(g *Gateway) { g.teamsAllowAll = true }, true},
		{"teams disarmed", func(g *Gateway) lib.TriggerCreator {
			return creatorOf(g, teamsBackend, "0a0b0c0d-0000-0000-0000-000000000001")
		}, func(g *Gateway) { g.cfg.TeamsRelayURL = "" }, false},
		{"mapped on discord", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, discordBackend, "112233") }, nil, true},
		{"unmapped on discord", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, discordBackend, "445566") }, nil, false},
		{"discord disarmed", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, discordBackend, "112233") },
			func(g *Gateway) { g.cfg.DiscordToken = "" }, false},
		{"inject eval principal", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, injectBackend, "eval-user") }, nil, true},
		{"inject non-eval principal", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, injectBackend, "staff-user") }, nil, false},
		{"inject unmapped", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, injectBackend, "nobody") }, nil, false},
		{"inject disarmed", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, injectBackend, "eval-user") },
			func(g *Gateway) { g.cfg.InjectListen = "" }, false},
		{"a2a door", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, a2aBackend, "caller") }, nil, false},
		{"a2a google door", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, a2aGoogleBackend, "alice@example.com") }, nil, false},
		{"console", func(g *Gateway) lib.TriggerCreator { return creatorOf(g, consoleBackend, consoleAuthor) }, nil, false},
		{"another backend's subject", func(g *Gateway) lib.TriggerCreator {
			return lib.TriggerCreator{Backend: slackBackend, Subject: requesterSubject(g.ps, gchatBackend, "alice@example.com")}
		}, nil, false},
		{"another install's salt", func(g *Gateway) lib.TriggerCreator {
			return lib.TriggerCreator{Backend: gchatBackend, Subject: NewPseudonymizer([]byte("other")).Hash("alice@example.com")}
		}, nil, false},
		{"a malformed subject", func(g *Gateway) lib.TriggerCreator {
			return lib.TriggerCreator{Backend: gchatBackend, Subject: "alice@example.com"}
		},
			func(g *Gateway) { g.gchatAllowAll = true }, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := creatorGateway()
			if tc.mutate != nil {
				tc.mutate(g)
			}
			if got := g.creatorAccepted(tc.creator(g)); got != tc.want {
				t.Fatalf("creatorAccepted = %v, want %v", got, tc.want)
			}
		})
	}
	_ = g
}
