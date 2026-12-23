package gateway

import (
	"fmt"
	"slices"
	"strings"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// EnvTierMembership is the operator-rendered membership list: comma-separated
// backend:user=tier entries (#3659, Tier 2c).
const EnvTierMembership = "A2A_TIER_MEMBERSHIP"

// TierMember is one person's tier: a backend, the plaintext user id on it as
// the allowlists name users, and the tier name.
type TierMember struct {
	Backend, User string
	Tier          capability.Tier
}

// ruleSteerTier names the refusal of a steer whose author is at another tier
// than the profile task it would reach, in the audit line.
const ruleSteerTier = "steer-tier"

// Refusals a tier decision posts in the room.
const (
	noticeProfileTierUndefined  = "your tier %s isn't defined on this install, so a profile task can't run for you; ask an administrator to define it or change your tier"
	noticeProfileTiersDiffer    = "people in this conversation are at different tiers (%s), and a task runs at one tier; start a new thread, or ask an administrator to put everyone at one tier"
	noticeProfileTierCeiling    = "tier %s allows more than this install's own access, so no profile task can run here; ask an administrator to check the install's settings"
	noticeProfileAuthorsUnknown = "this conversation has too many people in it to check their tiers; start a new thread to ask"
	noticeSteerTierDiffers      = "⚠️ not sent: the running task is at tier %s and you're at tier %s; ask someone at that tier to pass it on, or ask in a new thread"
)

// tierMemberBackends are the backends membership can name: the ones whose
// requester is one verified person. The console counts only for a turn whose
// ingress login token the gateway verified (#9346): an entry names that
// person by the token's subject, keyed under the one issuer the gateway's
// check accepts (consolePersonID), and the console's shared
// principal, which everyone on it without a verified token shares (#5557),
// can never match one. Not inject, the eval transport; and not the a2a
// door's eval class, whose caller names itself under a shared token. The
// door's two sign-in classes count: each verifies one person. A Teams entry
// matches the id the turn is attributed to (authorForLocked): the Entra
// object id, unless the Teams allowlist names the person by Bot Framework
// user id.
var tierMemberBackends = append(slices.Clone(teamBindingBackends), consoleBackend)

// teamBindingBackends are the backends a team binding's member can name:
// tierMemberBackends less the console, which #9346 doesn't extend to team
// bindings.
var teamBindingBackends = []string{gchatBackend, slackBackend, teamsBackend, discordBackend, a2aGoogleBackend, a2aEntraBackend}

// parseTierMembership reads A2A_TIER_MEMBERSHIP. An entry that isn't
// backend:user=tier, names an unknown backend or a tier that isn't a subject
// token, or repeats a person, is an error at boot: the operator renders the
// list from a validated CR, so a bad one is a bug, not a typo to skip.
func parseTierMembership(raw string) ([]TierMember, error) {
	var out []TierMember
	seen := map[string]bool{}
	for _, entry := range strings.Split(raw, ",") {
		entry = strings.TrimSpace(entry)
		if entry == "" {
			continue
		}
		who, tier, ok := strings.Cut(entry, "=")
		backend, user, ok2 := strings.Cut(who, ":")
		if !ok || !ok2 || strings.TrimSpace(user) == "" {
			return nil, fmt.Errorf("%s: entry %q isn't backend:user=tier", EnvTierMembership, entry)
		}
		if !slices.Contains(tierMemberBackends, backend) {
			return nil, fmt.Errorf("%s: entry %q names backend %q; want one of %s", EnvTierMembership, entry, backend, strings.Join(tierMemberBackends, ", "))
		}
		if !lib.ValidSubjectToken(tier) {
			return nil, fmt.Errorf("%s: entry %q names tier %q, which isn't a subject token", EnvTierMembership, entry, tier)
		}
		// A console subject is held to the login check's own rule
		// (consoleSubjectUsable), so an entry no verified token could
		// match fails here, at boot, instead of leaving its person at
		// read.
		if backend == consoleBackend && !consoleSubjectUsable(user) {
			return nil, fmt.Errorf("%s: entry %q names a console person as %q; want the login token's subject", EnvTierMembership, entry, user)
		}
		// The key a turn is matched on (requesterSubject): a Google Chat id
		// is case-blind, and so is an Entra object id (a GUID), on Teams as
		// on the door's Entra class, so two spellings of one person are a
		// repeat.
		key := backend + ":" + strings.TrimSpace(user)
		if backend == gchatBackend || backend == teamsBackend || backend == a2aEntraBackend {
			key = strings.ToLower(key)
		}
		if seen[key] {
			return nil, fmt.Errorf("%s: %s is listed twice", EnvTierMembership, key)
		}
		seen[key] = true
		out = append(out, TierMember{Backend: backend, User: user, Tier: capability.Tier(tier)})
	}
	return out, nil
}

// countConsoleMembers is how many entries name a console person.
func countConsoleMembers(members []TierMember) int {
	n := 0
	for _, m := range members {
		if m.Backend == consoleBackend {
			n++
		}
	}
	return n
}

// buildTierMembers keys the membership by requester: the backend and the
// HMAC'd subject a turn carries (requesterSubject).
//
// A console member is keyed under consoleIssuer, the issuer of the gateway's
// console login check, as consolePersonID: a subject is unique only within
// its issuer. With no check (consoleIssuer ""), no console turn is verified
// as anyone, so console members are left out.
func buildTierMembers(members []TierMember, ps *Pseudonymizer, consoleIssuer string) map[TaskRequester]capability.Tier {
	out := make(map[TaskRequester]capability.Tier, len(members))
	for _, m := range members {
		id := m.User
		switch m.Backend {
		case a2aGoogleBackend:
			// The door's caller for a verified email, as its turns carry it.
			id = a2aGoogleCaller(strings.TrimSpace(id))
		case a2aEntraBackend:
			// The door's caller for a verified object id, as its turns carry it.
			id = a2aEntraCaller(strings.TrimSpace(id))
		case consoleBackend:
			// The author a verified console turn carries (ConsoleAdapter).
			if consoleIssuer == "" {
				continue
			}
			id = consolePersonPrefix + consolePersonID(consoleIssuer, strings.TrimSpace(id))
		}
		if subject := requesterSubject(ps, m.Backend, id); subject != "" {
			out[TaskRequester{Backend: m.Backend, Subject: subject}] = m.Tier
		}
	}
	return out
}

// tierOf is one requester's tier: the membership's, else read. On the console
// only a verified person can be listed (consolePersonID): the shared
// principal, which can't tell its users apart (#5557), is read whatever the
// membership says, since no entry can name its id.
func (g *Gateway) tierOf(r TaskRequester) capability.Tier {
	if t, ok := g.tierMembers[r]; ok {
		return t
	}
	return capability.TierRead
}

// tierFor is the tier an AgentProfile task runs at for authors, the people
// whose text reaches it (delegateAuthors), replacing the install-wide read
// every requester used to get (#3659, Tier 2c). Each author needs an
// attested identity; each author's tier must be an interactive profile tier
// the tiers file defines; all of them must be at the same tier, or the turn
// is refused naming the tiers (Brian's decision: a thread runs at its
// authors' common tier, and never at a wider or narrower one picked for
// them); and that tier must fit under the install's AuthorityTier, leaving
// profile.run aside (OutsideCeiling). unknown says the author list overflowed:
// with any membership configured, an author left off it could be at another
// tier, so the turn is refused rather than guessed at.
func (g *Gateway) tierFor(authors []TaskRequester, unknown bool) (capability.Tier, error) {
	if unknown && len(g.tierMembers) > 0 {
		return "", refused(noticeProfileAuthorsUnknown)
	}
	var tier capability.Tier
	var tiers []string
	for _, a := range authors {
		if strings.TrimSpace(a.Subject) == "" {
			return "", refused(noticeProfileNoIdentity)
		}
		t := g.tierOf(a)
		if !slices.Contains(tiers, string(t)) {
			tiers = append(tiers, string(t))
		}
		tier = t
	}
	if len(tiers) == 0 {
		return "", refused(noticeProfileNoIdentity)
	}
	if len(tiers) > 1 {
		slices.Sort(tiers)
		return "", refused(noticeProfileTiersDiffer, strings.Join(tiers, ", "))
	}
	if !capability.IsInteractiveProfileTier(tier) {
		return "", refused(noticeProfileTierUndefined, tier)
	}
	if out := capability.OutsideCeiling(tier, g.cfg.AuthorityTier); len(out) > 0 {
		names := make([]string, len(out))
		for i, v := range out {
			names[i] = string(v)
		}
		// The verbs are plumbing: the log names them, the room doesn't.
		g.log.Warn("profile tier refused: it permits verbs the install's authority tier doesn't",
			"tier", tier, "authorityTier", g.cfg.AuthorityTier, "verbs", strings.Join(names, ","))
		return "", refused(noticeProfileTierCeiling, tier)
	}
	return tier, nil
}

// sessionPodTierFits reports whether a person's own turn by requester may
// reuse the conversation's live pod, as far as tiers go: with the
// tier-identity switch on, only when the incarnation is stamped with
// exactly the tier the turn would run at (SessionRecord.SessionTier). A pod
// keeps its working state from one turn to the next, so after a demotion
// it holds a higher tier's state, and after a promotion a lower tier's
// leftovers would run under the higher one; an unstamped incarnation's
// tier isn't known. Either way the turn starts a fresh pod. A turn that
// carries no session turn credential is handed no tier-scoped access, so
// it has no tier to match: it stands as sessionTierUncredentialed, so it
// doesn't run on a pod a tier's turns left state on, and a tier's turn
// doesn't run on a pod it left state on.
func (g *Gateway) sessionPodTierFits(rec *SessionRecord, requester TaskRequester, clusterView bool) bool {
	if !g.cfg.TierIdentity {
		return true
	}
	return rec.BusSession != "" && rec.SessionTierFor == rec.BusSession &&
		rec.SessionTier == g.sessionTurnStamp(requester, clusterView && g.credentialsSessionTurn(taskStart{Requester: requester}, true))
}

// sessionTierUncredentialed is the stamp a turn without a session turn
// credential leaves: not a tier name (tier names are DNS labels), so no
// tier's turn matches it.
const sessionTierUncredentialed = "(uncredentialed)" // #nosec G101 -- a pod-reuse stamp value, not a credential

// sessionTurnStamp is what a person's turn by requester stamps: its tier
// when it is credentialed, sessionTierUncredentialed otherwise.
func (g *Gateway) sessionTurnStamp(requester TaskRequester, credentialed bool) string {
	if !credentialed {
		return sessionTierUncredentialed
	}
	return string(g.tierOf(requester))
}

// stampSessionTier records, for a person's own turn starting on the
// conversation's own session pod, the tier the pod now holds state from:
// with the switch on, every person's turn stamps (sessionTurnStamp); with
// it off, every turn clears the stamp, since turns then share one identity
// whatever their tier and the pod's state is no longer one tier's.
func (g *Gateway) stampSessionTier(rec *SessionRecord, requester TaskRequester, credentialed bool) {
	if !g.cfg.TierIdentity {
		rec.SessionTier, rec.SessionTierFor = "", ""
		return
	}
	rec.SessionTier, rec.SessionTierFor = g.sessionTurnStamp(requester, credentialed), rec.BusSession
}

// sessionTierRefusalAhead is sessionTierRefusal for a person's own turn,
// asked before the route moves, for the pod the turn will run on: the live
// pod's own authors when it is reused, and, for a fresh pod, every author
// still on the record, as delegateAuthors reads them once a new incarnation
// has replaced the current one. It changes nothing.
func (g *Gateway) sessionTierRefusalAhead(rec *SessionRecord, requester TaskRequester, fresh, clusterView bool) string {
	if fresh {
		next := *rec
		next.BusSession = ""
		rec = &next
	}
	return g.sessionTierRefusal(rec, taskStart{Requester: requester}, true, clusterView)
}

// sessionTierRefusal is the notice that refuses a person's own turn on a
// session pod whose thread's authors (delegateAuthors) are at different
// tiers, or "" to let it run. Only with the tier-identity switch on
// (Config.TierIdentity): each tier then has its own ServiceAccount, and a
// session pod keeps its working state (files, a kubeconfig, a clone) from
// one turn to the next, so a thread that mixed tiers would let a lower
// tier's turn read what a higher tier's turn left. The rule is a profile
// task's (tierFor), with its notice, which names the way out (a new thread;
// /new also starts the authors over). Off, each turn carries its own
// author's tier, as before. Only a turn that carries a session turn
// credential is held to it (mintsSessionTurnCredential): a turn without
// one is handed no tier-scoped access.
func (g *Gateway) sessionTierRefusal(rec *SessionRecord, ts taskStart, ownSession, clusterView bool) string {
	if !g.cfg.TierIdentity || !clusterView || !g.mintsSessionTurnCredential(ts, ownSession) {
		return ""
	}
	authors, unknown, _ := delegateAuthors(rec, ts.Requester)
	if unknown && len(g.tierMembers) > 0 {
		return noticeProfileAuthorsUnknown
	}
	var tiers []string
	for _, a := range authors {
		if t := string(g.tierOf(a)); !slices.Contains(tiers, t) {
			tiers = append(tiers, t)
		}
	}
	if len(tiers) > 1 {
		slices.Sort(tiers)
		return fmt.Sprintf(noticeProfileTiersDiffer, strings.Join(tiers, ", "))
	}
	return ""
}
