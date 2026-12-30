package gateway

import (
	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// runClaimsFor is the run claims (#4685, Track 7) a task's grant binds and
// its submission's authority block claims: one value, which startTaskWith
// mints into the grant (mintTaskCapability) and renders into the block
// (Authority.RunClaims), so the verifier, which holds the two equal both
// ways, never sees them differ.
//
// The zero value, none, unless every one of these holds:
//   - the gateway is armed to mint them (Config.MintRunClaims);
//   - the task is a profile task (a route): only profile.run compares them;
//   - the chain is a person's, not a built-in schedule's: the task's tier is
//     one a person holds (capability.IsInteractiveProfileTier), never
//     unattended, and nothing marks it below a built-in schedule's run;
//   - its requester came in through a door a person speaks through
//     (mintsRunClaims): never the A2A doors, whose callers reach the door
//     through a program and are admitted under a rule of their own, or the
//     console, whose users share one identity;
//   - its requester is a verified human's: a backend token and the
//     install's pseudonym ("hmac:" plus 32 hex, lib.ValidateRequester). A
//     trigger's requester (its schedule's name) never has that shape, and a
//     sender the ingress could not verify never reaches a task.
//
// Below a user schedule's run (#5624; ts.ScheduledRun set), the same switch,
// door and requester shape hold, and the claims are the creator as requester
// and the schedule as scheduledRun, never interactive: no human turn is at
// that chain's root. The run itself mints them at ingress
// (handleTriggerSubmit).
//
// The requester is the chain's: a child, a wake and a batch child copy their
// parent's entry, so every task below a human turn names the human who
// started it. Interactive is that turn's own root alone (isTurnRoot); every
// task below it carries the requester without it.
func (g *Gateway) runClaimsFor(ts taskStart) capability.RunClaims {
	if !g.cfg.MintRunClaims || ts.Route == nil {
		return capability.RunClaims{}
	}
	if ts.ScheduledRun == "" && (ts.Scheduled || !capability.IsInteractiveProfileTier(ts.Route.Tier)) {
		return capability.RunClaims{}
	}
	if !mintsRunClaims(ts.Requester.Backend) || lib.ValidateRequester(ts.Requester.Backend, ts.Requester.Subject) != nil {
		return capability.RunClaims{}
	}
	// A task below a user schedule's run (#5624): the schedule's claims, the
	// creator as requester and the schedule it belongs to, never interactive
	// (no human turn is at its root). The run itself mints them at ingress
	// (handleTriggerSubmit); every task below copies the parent's entry.
	if ts.ScheduledRun != "" {
		if lib.ValidateScheduledRun(lib.ScheduledRunOriginUser, ts.ScheduledRun) != nil {
			return capability.RunClaims{}
		}
		return capability.RunClaims{
			Requester:    &capability.Requester{Backend: ts.Requester.Backend, Subject: ts.Requester.Subject},
			ScheduledRun: &capability.ScheduledRun{Origin: lib.ScheduledRunOriginUser, Schedule: ts.ScheduledRun},
		}
	}
	return capability.RunClaims{
		Requester:   &capability.Requester{Backend: ts.Requester.Backend, Subject: ts.Requester.Subject},
		Interactive: isTurnRoot(ts),
	}
}

// isTurnRoot says ts is a human turn's own task, the one startTask opens:
// no role, no via and a top-level submission. Each is checked, so any one
// mark of a task minted below the turn (a child or a wake's role, a via, a
// child submission) keeps it from the interactive claim. A profile task's
// child is a fresh root grant, which no Narrows ever compares with its
// parent's, so this is where it is kept from the claim; the dispatcher's
// refusal of an interactive child submission is the backstop.
func isTurnRoot(ts taskStart) bool {
	return ts.Role == "" && ts.Authority.Via == nil && ts.Route != nil && ts.Route.Kind == lib.SubmitKindTop
}

// authorityRunClaims is c as the authority block's runClaims object, nil
// (no key) when c names none.
func authorityRunClaims(c capability.RunClaims) *AuthorityRunClaims {
	if c.Requester == nil && !c.Interactive && c.ScheduledRun == nil {
		return nil
	}
	return &AuthorityRunClaims{Requester: c.Requester, Interactive: c.Interactive, ScheduledRun: c.ScheduledRun}
}

// mintsRunClaims says a requester from backend may carry run claims: the chat
// backends, where a person is verified by the platform, and the inject door,
// which is armed only on an eval install (A2A_INJECT_BACKEND on the operator,
// off unless set) and drops any author its own map doesn't resolve to an
// eval principal (resolveInjectPrincipal). The A2A doors (a2a, a2a-google,
// a2a-entra) are left out: the Google and Entra classes verify a person, but
// the person reaches the door through a program, and a door caller is held to
// a rule of its own (doorUnlisted, delegation.go), so they mint nothing until
// a decision admits them. The console is left out: its shared author
// (consoleAuthor) names no one, and a person the gateway verified a login for
// (#9208) gets a requester and, when membership lists them, a tier of their
// own (#9346), but no run claims: a session turn's credential, run claims
// and user schedules stay off the console until a decision admits it. An allow
// list, so a backend added later mints nothing until it is listed here.
func mintsRunClaims(backend string) bool {
	switch backend {
	case discordBackend, slackBackend, gchatBackend, teamsBackend, injectBackend:
		return true
	}
	return false
}
