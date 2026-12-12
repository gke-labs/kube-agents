package gateway

import "strings"

// The platform agent's trusted-human allowlists, rendered by the operator from
// the PlatformAgent CR's integration.{googleChat,slack,teams}.allowedUsers
// (Teams only while the gateway's Teams backend is armed). They
// gate the one thing the ingress allowlist does not: a session asking the
// gateway to mint a child task to the platform agent on a human's behalf
// (spec-chatops-gateway.md, "Sessions by default"). The names are spelled
// here and in the operator; the conformance suite pins them equal.
const (
	EnvTargetAllowedUsersGchat = "A2A_TARGET_ALLOWED_USERS_GCHAT"
	EnvTargetAllowedUsersSlack = "A2A_TARGET_ALLOWED_USERS_SLACK"
	EnvTargetAllowedUsersTeams = "A2A_TARGET_ALLOWED_USERS_TEAMS"
)

// The A2A door's delegation lists, one per door class (gke-labs#2478): who,
// among the callers a class admits, may have their session delegate at all,
// to the platform agent or to any AgentProfile. Unlike the lists above they
// are the door's, not a target's, because the door is held to a rule of its
// own (doorRefusal): no list for a class is nobody, where no list for a chat
// backend is everyone its ingress admits. Entries are in each class's own
// vocabulary: the eval class's caller name (its principal-map key without
// the a2a: prefix), a Google-verified email, an Entra object id.
const (
	EnvTargetAllowedUsersA2A       = "A2A_TARGET_ALLOWED_USERS_A2A"
	EnvTargetAllowedUsersA2AGoogle = "A2A_TARGET_ALLOWED_USERS_A2A_GOOGLE"
	EnvTargetAllowedUsersA2AEntra  = "A2A_TARGET_ALLOWED_USERS_A2A_ENTRA"
)

// targetPlatform is the only target with a rendered list today.
const targetPlatform = "platform"

// doorDelegators is Config.DoorDelegateAllowedUsers compiled for lookup:
// door backend -> set of requester subjects (listedSubject of each entry).
// A backend with no entry has no list, which for the door is nobody.
type doorDelegators map[string]map[string]bool

// isA2ADoorBackend reports the backends of the A2A door's three identity
// classes: the eval class (bearer token and principal map), the Google
// sign-in class and the Entra sign-in class.
func isA2ADoorBackend(backend string) bool {
	return backend == a2aBackend || backend == a2aGoogleBackend || backend == a2aEntraBackend
}

func buildDoorDelegators(cfg *Config, ps *Pseudonymizer) doorDelegators {
	out := doorDelegators{}
	for backend, ids := range cfg.DoorDelegateAllowedUsers {
		set := map[string]bool{}
		for _, id := range ids {
			if subject := listedSubject(ps, backend, id); subject != "" {
				set[subject] = true
			}
		}
		// An empty set is kept: a list that is present but blank admits
		// nobody, as a target list's does.
		out[backend] = set
	}
	return out
}

// doorRefusal is the rule a delegation is refused under when the person
// checked (by backend and requesterSubject) came in through the A2A door,
// or "" when they pass the door's rule. It applies to every target, the
// platform agent and every AgentProfile alike: no list for the person's
// class refuses under ruleDelegationDoorUnlisted, and a list that does not
// name them refuses under rule, the caller's own rule for whoever is checked
// (the requester, a steer author, an incarnation-set member). A backend that
// is not the door's always passes here.
//
// No list is nobody because a chat backend's ingress allowlist is a list of
// people an operator chose, while the door admits programs, so the door
// delegates only under a list of its own (spec-chatops-gateway.md, "Sessions
// by default"). bnaylor decided that on 2026-10-06, and on 2026-10-07 that
// the Google and Entra sign-in classes are held to the same rule: their
// callers are verified people, but they reach the door through a program.
//
// The inject door (backend "inject") is deliberately not included, and is
// not an oversight to fix: it exists only where an operator arms it on a dev
// or eval install, its principal map already names who may use it, and the
// live runs and evals exercise delegation through it. Its absent list stays
// everyone its map admits, as a chat backend's does.
func (g *Gateway) doorRefusal(backend, subject, rule string) string {
	if !isA2ADoorBackend(backend) {
		return ""
	}
	set := g.doorDelegators[backend]
	if set == nil {
		return ruleDelegationDoorUnlisted
	}
	if subject == "" || !set[subject] {
		return rule
	}
	return ""
}

// targetAllowed is Config.TargetAllowedUsers compiled for lookup: target ->
// backend -> set of requester subjects (requesterSubject of each entry), so
// the set compares against the pseudonym the session KV stores and never
// against plaintext.
type targetAllowed map[string]map[string]map[string]bool

// requesterSubject is the requester as the gateway stores and compares it:
// the author id normalized in its backend's vocabulary (trimmed; Google Chat
// ids are emails and lowercased, Teams ids are lowercased as its ingress
// list is, Slack member ids and every other backend's kept exact), then
// pseudonymized under the install salt the way the
// authority block's identifiers are. The session-state KV holds this and not
// the id (spec-chatops-gateway.md, "Identifiers in `authority` are
// pseudonymous"), and the target allowlists are hashed through the same
// function, so the two sides cannot normalize differently. An id that is
// blank after trimming has no subject: "".
func requesterSubject(ps *Pseudonymizer, backend, authorID string) string {
	id := strings.TrimSpace(authorID)
	if backend == gchatBackend || backend == teamsBackend {
		id = strings.ToLower(id)
	}
	return ps.Hash(id)
}

func buildTargetAllowed(cfg *Config, ps *Pseudonymizer) targetAllowed {
	out := targetAllowed{}
	for target, byBackend := range cfg.TargetAllowedUsers {
		for backend, ids := range byBackend {
			set := map[string]bool{}
			for _, id := range ids {
				if subject := requesterSubject(ps, backend, id); subject != "" {
					set[subject] = true
				}
			}
			// An empty set is kept: a list that is present but blank
			// admits nobody (#2207's rule for the Chat ingress list).
			if out[target] == nil {
				out[target] = map[string]map[string]bool{}
			}
			out[target][backend] = set
		}
	}
	return out
}

// targetAllows answers whether the requester whose subject (requesterSubject,
// as a history entry's TaskRequester stores it) came in on backend may reach
// target. No list for the (target, backend) pair means the ingress allowlist
// is the only gate, which is today's bound, so the answer is true. Under a
// list, a blank subject is never a member, and an empty list has none. The
// A2A door's backends are the one exception to the absent-list rule, and the
// delegation checks them against the door's own lists before asking here
// (doorRefusal).
func (g *Gateway) targetAllows(target, backend, subject string) bool {
	set := g.targetAllowed[target][backend]
	if set == nil {
		return true
	}
	return subject != "" && set[subject]
}

// splitList parses a comma-separated env value, dropping blanks.
func splitList(raw string) []string {
	var out []string
	for _, s := range strings.Split(raw, ",") {
		if s = strings.TrimSpace(s); s != "" {
			out = append(out, s)
		}
	}
	return out
}
