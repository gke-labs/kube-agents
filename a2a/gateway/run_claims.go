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
//   - the chain is a person's, not a schedule's: the task's tier is one a
//     person holds (capability.IsInteractiveProfileTier), never unattended,
//     and nothing marks it below a scheduled run;
//   - its requester is a verified human's: a backend token and the
//     install's pseudonym ("hmac:" plus 32 hex, lib.ValidateRequester). A
//     trigger's requester (its schedule's name) never has that shape, and a
//     sender the ingress could not verify never reaches a task.
//
// The requester is the chain's: a child, a wake and a batch child copy their
// parent's entry, so every task below a human turn names the human who
// started it. Interactive is that turn's own root alone (isTurnRoot); every
// task below it carries the requester without it.
func (g *Gateway) runClaimsFor(ts taskStart) capability.RunClaims {
	if !g.cfg.MintRunClaims || ts.Route == nil {
		return capability.RunClaims{}
	}
	if ts.Scheduled || !capability.IsInteractiveProfileTier(ts.Route.Tier) {
		return capability.RunClaims{}
	}
	if lib.ValidateRequester(ts.Requester.Backend, ts.Requester.Subject) != nil {
		return capability.RunClaims{}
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
	if c.Requester == nil && !c.Interactive {
		return nil
	}
	return &AuthorityRunClaims{Requester: c.Requester, Interactive: c.Interactive}
}
