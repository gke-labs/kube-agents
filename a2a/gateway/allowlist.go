package gateway

import (
	"slices"
	"strings"
)

// The platform agent's trusted-human allowlists, rendered by the operator from
// the PlatformAgent CR's integration.{googleChat,slack,teams}.allowedUsers
// (Teams only while the gateway's Teams backend is armed). They gate what the
// ingress allowlist does not: a session asking the gateway to mint a child
// task to the platform agent on a human's behalf, and the session pod's
// temporary read-only cluster view (spec-chatops-gateway.md, "Sessions by
// default"). The names are spelled here and in the operator; the conformance
// suite pins them equal.
const (
	EnvTargetAllowedUsersGchat = "A2A_TARGET_ALLOWED_USERS_GCHAT"
	EnvTargetAllowedUsersSlack = "A2A_TARGET_ALLOWED_USERS_SLACK"
	EnvTargetAllowedUsersTeams = "A2A_TARGET_ALLOWED_USERS_TEAMS"
)

// targetPlatform is the only target with a rendered list today.
const targetPlatform = "platform"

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
// A2A door's backend is the one exception to the absent-list rule, and the
// delegation checks it before asking here (doorUnlisted).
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

// platformAllowsRequester reports whether a passes the platform agent's
// AllowedUsers and A2A-door gate — the same check a delegation to platform
// enforces (authorRefusal).
func (g *Gateway) platformAllowsRequester(a TaskRequester) bool {
	return g.authorRefusal(targetPlatform, a, ruleDelegationAllowedUsers) == ""
}

// clusterViewAllowed reports whether a session pod serving authors (plus
// unknown when the author set overflowed or aged past AskTTL) may mount the
// temporary read-only cluster view.
//
// The view reads clusters under the platform agent's broker scope, so it
// enforces the same gate as a delegation to platform: Config.SessionClusterView
// must be on, authors must be non-empty, every author must pass
// platformAllowsRequester, and an incomplete author set fails closed whenever
// any platform allowlist is configured (without one, every chat user passes
// platformAllowsRequester so sessionTierRefusal still owns unknown-author
// handling, and A2A-door callers still fail on their own requester check via
// doorUnlisted).
func (g *Gateway) clusterViewAllowed(authors []TaskRequester, unknown bool) bool {
	if g.cfg == nil || !g.cfg.SessionClusterView || len(authors) == 0 {
		return false
	}
	if unknown && len(g.targetAllowed[targetPlatform]) > 0 {
		return false
	}
	for _, a := range authors {
		if !g.platformAllowsRequester(a) {
			return false
		}
	}
	return true
}

// clusterViewAllowedForTurn reports whether a session turn on rec with
// requester and extraAuthors (e.g. a wake's carried steer authors) may run
// with the cluster view. When fresh is true, rec is evaluated as a new
// incarnation whose primer may replay every earlier turn on the record;
// when fresh is false, rec is evaluated on its live incarnation's authors.
func (g *Gateway) clusterViewAllowedForTurn(rec *SessionRecord, requester TaskRequester, extraAuthors []TaskRequester, extraUnknown, fresh bool) bool {
	if g.cfg == nil || !g.cfg.SessionClusterView {
		return false
	}
	eval := rec
	if fresh {
		next := *rec
		next.BusSession = ""
		eval = &next
	}
	authors, unknown, _ := delegateAuthors(eval, requester)
	for _, a := range extraAuthors {
		if !slices.Contains(authors, a) {
			authors = append(authors, a)
		}
	}
	unknown = unknown || extraUnknown || len(authors) > sessionAuthorCap
	return g.clusterViewAllowed(authors, unknown)
}

// turnClusterViewAllowed reports whether ts on rec's own session pod is
// permitted to run with the cluster view. For a live reused pod stamped
// podClusterViewOff, it returns false; for a fresh pod about to be spawned, it
// checks both already-seeded incarnation authors (e.g. a wake's inherited set)
// and every earlier turn on rec.Tasks that buildRehydrationPrimer could replay.
func (g *Gateway) turnClusterViewAllowed(rec *SessionRecord, ts taskStart) bool {
	if g.cfg == nil || !g.cfg.SessionClusterView {
		return false
	}
	if rec.PodName != "" && rec.PodName == rec.BusSession && rec.PodClusterViewFor == rec.BusSession && rec.PodClusterView == podClusterViewOff {
		return false
	}
	if rec.PodName == "" && rec.warmClaim == "" {
		inherited, inheritedUnknown, _ := rec.sessionAuthorsOf()
		extra := append(slices.Clone(inherited), ts.SteerAuthors...)
		return g.clusterViewAllowedForTurn(rec, ts.Requester, extra, inheritedUnknown || ts.SteerAuthorsOverflow, true)
	}
	return g.clusterViewAllowedForTurn(rec, ts.Requester, ts.SteerAuthors, ts.SteerAuthorsOverflow, false)
}

// recordPodHasClusterView reports whether rec's current incarnation has (or
// may have) the temporary session cluster view. A pod explicitly stamped
// podClusterViewOn or podClusterViewOff for the current BusSession answers
// from its stamp (even across a restart that flipped SessionClusterView). An
// unstamped incarnation (e.g. from an older gateway before this field existed)
// returns true if any record field on the current BusSession proves the pod
// had the cluster view (a credentialed tier stamp, or a session turn
// credential / due / interactive mark on a task addressed to BusSession —
// none of which are ever set when SessionClusterView is off), and otherwise
// fails closed to Config.SessionClusterView.
func (g *Gateway) recordPodHasClusterView(rec *SessionRecord) bool {
	if rec != nil && rec.BusSession != "" {
		if rec.PodClusterViewFor == rec.BusSession {
			switch rec.PodClusterView {
			case podClusterViewOn:
				return true
			case podClusterViewOff:
				return false
			}
		}
		if rec.SessionTierFor == rec.BusSession && rec.SessionTier != "" && rec.SessionTier != sessionTierUncredentialed {
			return true
		}
		for _, ref := range rec.Tasks {
			if ref.Addressee == rec.BusSession && (ref.SessionCredential != nil || ref.SessionCredentialDue || ref.Interactive) {
				return true
			}
		}
	}
	return g.cfg != nil && g.cfg.SessionClusterView
}

// liveReuseClusterView picks the cluster-view state rec's live pod must match
// to be reused for a turn whose live authors permit wantLiveView and whose
// fresh incarnation (replaying rec.Tasks) would permit wantFreshView:
//
//   - !wantLiveView -> false: a live cluster-view pod must retire.
//   - wantLiveView && !wantFreshView on a pod stamped podClusterViewOff ->
//     false: retiring the off pod would only cold-spawn another off pod, so
//     reuse it without the cluster view instead of thrashing.
//   - otherwise -> true: a live on pod is reused, and a live off pod retires
//     to upgrade to on when wantFreshView is true.
func (g *Gateway) liveReuseClusterView(rec *SessionRecord, wantLiveView, wantFreshView bool) bool {
	if !wantLiveView {
		return false
	}
	if !wantFreshView && rec != nil && rec.BusSession != "" &&
		rec.PodClusterViewFor == rec.BusSession && rec.PodClusterView == podClusterViewOff {
		return false
	}
	return true
}

// sessionPodClusterViewFits reports whether rec's live incarnation's
// cluster-view state matches wantClusterView so a turn may reuse it.
//
//   - A pod stamped on fits only wantClusterView=true.
//   - A pod stamped off fits only wantClusterView=false.
//   - An unstamped pod (written by an older gateway) never fits
//     wantClusterView=false when Config.SessionClusterView is on (fail closed:
//     that pod may carry cluster-view credentials); for wantClusterView=true
//     (or when Config.SessionClusterView is off), it defers to the spawner's
//     live Pod spec check (podHasClusterView).
func (g *Gateway) sessionPodClusterViewFits(rec *SessionRecord, wantClusterView bool) bool {
	if rec != nil && rec.BusSession != "" && rec.PodClusterViewFor == rec.BusSession {
		switch rec.PodClusterView {
		case podClusterViewOn:
			return wantClusterView
		case podClusterViewOff:
			return !wantClusterView
		}
	}
	if !wantClusterView && g.cfg != nil && g.cfg.SessionClusterView {
		return false
	}
	return true
}
