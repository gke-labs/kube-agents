package gateway

import (
	"slices"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// creatorAccepted reports whether a user schedule's creator (#5624, Track 7)
// still has an identity this install accepts, at the moment the schedule
// fires: the gate the creator's own turn would pass today, and nothing wider.
// A creator is a backend and the install's pseudonym for a person on it
// (requesterSubject), so the check is a forward lookup: does the backend's
// ingress still admit some id whose pseudonym is this one? No pseudonym is
// inverted.
//
//   - gchat, slack, teams: the backend is armed, and its ingress allowlist
//     lists an id whose pseudonym is the subject, or the backend admits every
//     sender (allow-all), as its ingress does. On slack, an id the principal
//     map maps to a refused principal is refused here too (slackPrincipal).
//   - discord: armed, and the principal map maps an id whose pseudonym is
//     the subject, its ingress rule (an unmapped Discord sender is dropped).
//   - inject, the eval door: armed (A2A_INJECT_BACKEND), and its map maps an
//     id whose pseudonym is the subject to an eval: principal, the rule its
//     ingress and the run claims' mint both use.
//
// Every other backend is refused: the A2A doors, whose callers are agents;
// the console, whose users share one identity; and any name not listed here,
// so a backend added later admits no creator until it is.
func (g *Gateway) creatorAccepted(c lib.TriggerCreator) bool {
	if lib.ValidateRequester(c.Backend, c.Subject) != nil {
		return false
	}
	hashes := func(backend string, ids []string) bool {
		return slices.ContainsFunc(ids, func(id string) bool { return requesterSubject(g.ps, backend, id) == c.Subject })
	}
	switch c.Backend {
	case gchatBackend:
		return backendArmed(g.cfg, gchatBackend) && (g.gchatAllowAll || hashes(gchatBackend, setKeys(g.gchatAllowed)))
	case teamsBackend:
		return backendArmed(g.cfg, teamsBackend) && (g.teamsAllowAll || hashes(teamsBackend, setKeys(g.teamsAllowed)))
	case slackBackend:
		if !backendArmed(g.cfg, slackBackend) {
			return false
		}
		if g.slackAllowAll {
			// Any member is admitted, as at ingress; a member the map
			// refuses can't be told apart by pseudonym, so the refusal is
			// checked over the map's own entries.
			return !slices.ContainsFunc(g.pm.Users(), func(id string) bool {
				_, reserved := g.slackPrincipal(id)
				return reserved && requesterSubject(g.ps, slackBackend, id) == c.Subject
			})
		}
		return slices.ContainsFunc(setKeys(g.slackAllowed), func(id string) bool {
			p, _ := g.slackPrincipal(id)
			return p != "" && requesterSubject(g.ps, slackBackend, id) == c.Subject
		})
	case discordBackend:
		return backendArmed(g.cfg, discordBackend) && hashes(discordBackend, g.pm.Users())
	case injectBackend:
		return g.cfg.InjectArmed() && g.injectAudience != nil && hashes(injectBackend, g.injectAudience.Users())
	}
	return false
}

// backendArmed is whether cfg arms the chat backend named name.
func backendArmed(cfg *Config, name string) bool {
	for _, b := range backendArms {
		if b.name == name {
			return b.armed(cfg)
		}
	}
	return false
}

// setKeys is the members of a set, in no order.
func setKeys(m map[string]bool) []string {
	out := make([]string, 0, len(m))
	for k, ok := range m {
		if ok {
			out = append(out, k)
		}
	}
	return out
}
