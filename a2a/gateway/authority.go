package gateway

import (
	"context"
	"encoding/json"

	"github.com/gke-labs/kube-agents/a2a/capability"
)

// The authority block is the request-level field the gateway populates at
// ingress: who asked, verified how, in front of whom, and what this request is
// permitted to do.
//
// `requester` and `audience` are ADVISORY and stay that way. Nothing stops
// another bus client from inventing them, so consumers MUST NOT authorize tool
// or cluster actions on them. As an interim exception until the capability
// grant (#1884) carries the pseudonymous subject directly, after a task's
// capability is verified the hermes-bridge passes `requester.principal` and
// `audience.kind` into the pod's local session-kv store so the conversational
// memory provider can scope personal memory per speaker and fail closed in
// shared threads.
//
// `grants` is not advisory, and it is not a claim either. It carries a
// reference — a key in the `cap` bucket and the revision the write returned —
// and the capability it names was written on a subject only the gateway may
// publish to. A consumer does not read the entry (no broker may) and does not
// trust the block: it hands the reference to the verifier, which reads the
// chain and answers whether a verb is permitted. Inventing a reference gets an
// attacker a key the gateway never wrote, or one whose delegate is somebody
// else; both are refused. See docs/architecture/09-capability-envelope.md.

// rosterCap bounds the audience snapshot; past it rosterComplete is false and
// the eventual LCD tool reads membership live instead (decided 8/24).
const rosterCap = 32

// AuthorityRequester identifies who asked. All identifiers are pseudonymous:
// HMAC under the install salt (decided 8/24).
type AuthorityRequester struct {
	Principal  string       `json:"principal"`
	Backend    string       `json:"backend"`
	Subject    AuditSubject `json:"subject"`
	VerifiedBy string       `json:"verifiedBy"`
}

// AuditSubject is the block's requester subject: the hash of the raw,
// case-preserved author id, which the cross-surface audit join keys on
// (resolvePrincipal's Google Chat case says why it keeps the case). It is the
// AUDIT pseudonym, not the MEMBERSHIP one: tier membership, the allow lists,
// the schedule creator and a task's run claims key on requesterSubject
// (TaskRequester.Subject, runClaims.requester.subject), which normalizes the
// id per backend, so the two differ for a mixed-case Google Chat or Teams id.
// Its own type, so an authorization check that takes a membership subject (a
// string) can't be handed this one without a visible conversion; nothing
// should compare the two.
type AuditSubject string

// AuthorityAudience snapshots the room at the moment of the ask. Snapshots,
// deliberately: when the classifier later asks "who could have read this,"
// the answer is in the envelope for that turn.
type AuthorityAudience struct {
	Conversation   string   `json:"conversation"`
	Kind           string   `json:"kind"`
	Roster         []string `json:"roster"`
	RosterComplete bool     `json:"rosterComplete"`
}

// AuthorityVia names the task and session on whose request the gateway
// minted this task. Attribution, like Requester and Audience: advisory,
// populated by the gateway only, absent on a task a human turn started.
type AuthorityVia struct {
	TaskID  string `json:"taskId"`
	Session string `json:"session"`
	// WaitCards is set on a session's single child on platform (#8909): the
	// executor holds its turn while the kanban cards it files run and ends it
	// with their answer, as it does a console turn, so the session's wake
	// carries the cards' answer. Additive: an executor that does not read it
	// ends the child at its acknowledgement, as before.
	WaitCards bool `json:"waitCards,omitempty"`
	// ProfileChain and Scope are set on a child whose parent is an
	// AgentProfile task (#5686): the parent's carried chain (the waiting
	// profile tasks above the parent, nearest last) and the parent's own
	// scope. The dispatcher re-checks the chain and scope rules from them, and
	// refuses a profile parent's child that lacks Scope, which is what an
	// older gateway (one that never ran the checks) sends.
	ProfileChain []string `json:"profileChain,omitempty"`
	Scope        string   `json:"scope,omitempty"`
	// Delegate is set on a wake's via when the gateway lets that wake
	// delegate again (wakeMayDelegate, #6861): a session wake under the
	// depth bound with no card report still to come. A reused pod's adapter
	// reads it (delegateOffForTask); without it a via means no delegate
	// tool, as it always has, so a delegated child, a profile task and an
	// older gateway's wake all run without the tool.
	Delegate bool `json:"delegate,omitempty"`
}

// AuthorityGrants is what `grants` carries: a reference and nothing else.
//
// Deliberately not the tier and the scope. Putting them on the wire would let a
// consumer authorize on content it did not verify, which is the one thing 09
// forbids, and it would do it in the shape that looks most like working code.
type AuthorityGrants struct {
	Capability capability.Ref `json:"capability"`
}

// Authority is the block. Build it with BuildAuthority and render it once per
// envelope with Render, which is where the capability reference goes in: one
// task has one capability, minted at ingress, referenced by the submission and
// by every steer and cancel that follows it.
type Authority struct {
	Requester AuthorityRequester `json:"requester"`
	Audience  AuthorityAudience  `json:"audience"`
	Via       *AuthorityVia      `json:"via,omitempty"`
	// Trigger is the unattended trigger a trigger's submission claims
	// (trigger_ingress.go): the one the task's grant binds, which the
	// dispatcher reads back (capability.TriggerFromAuthority) and the
	// verifier holds equal to the grant's. Only the trigger ingress sets it,
	// and Attribution leaves it out, so no later task inherits it.
	Trigger *capability.Trigger `json:"trigger,omitempty"`
	// RunClaims are the run claims a profile task's submission claims
	// (#4685, Track 7), which the dispatcher reads back
	// (capability.RunClaimsFromAuthority) and the verifier holds equal to
	// the grant's. Only startTaskWith sets it, from runClaimsFor, the one
	// value it also mints into the grant; it overwrites whatever the block
	// it was handed carried, and Attribution leaves it out, so no later task
	// inherits it. Nil, rendered as no key at all, names none.
	RunClaims *AuthorityRunClaims `json:"runClaims,omitempty"`
	// ChildScript is the child script a script child's submission claims
	// (#8282), which the dispatcher reads back
	// (capability.ChildScriptFromAuthority) and the verifier holds equal to
	// the grant's. Only startTaskWith sets it, from the task's route, the one
	// value mintTaskCapability mints into the grant; it overwrites whatever
	// the block it was handed carried, and Attribution leaves it out, so no
	// later task, a script child's own child among them, inherits it.
	ChildScript string `json:"childScript,omitempty"`
	// Depth is a child submission's delegation depth (#9355): 1 for a
	// top-level task's child, 2 for its grandchild. The dispatcher reads it
	// back (capability.DepthFromAuthority) to let a scheduled chain's
	// grandchildren take the last shared slot its children may not. Only
	// startTaskWith sets it, from the gateway's own record of the parent
	// (taskStart.Depth, the parent's recorded depth plus one), never from
	// anything the submitting task sends; it overwrites whatever the block
	// it was handed carried, and Attribution leaves it out, so no later
	// task inherits it. Zero, rendered as no key, is anything but a profile
	// child's.
	Depth  int             `json:"depth,omitempty"`
	Grants json.RawMessage `json:"grants"`
}

// AuthorityRunClaims is the authority block's runClaims object: the claims
// under the keys the grant spells them with: requester and interactive for a
// human turn, requester and scheduledRun for a user schedule's run (#5624).
type AuthorityRunClaims struct {
	Requester    *capability.Requester    `json:"requester,omitempty"`
	Interactive  bool                     `json:"interactive,omitempty"`
	ScheduledRun *capability.ScheduledRun `json:"scheduledRun,omitempty"`
}

// Render marshals the block for one envelope. A nil ref renders `grants: null`,
// which is what a turn with no task behind it carries — a status ask, a
// refusal, anything the gateway answers itself.
func (a Authority) Render(ref *capability.Ref) json.RawMessage {
	a.Grants = json.RawMessage("null")
	if ref != nil {
		// Marshal of this struct cannot fail; leaving grants null if it
		// somehow did is the fail-closed degradation, because an
		// executor refuses a task with no capability.
		if b, err := json.Marshal(AuthorityGrants{Capability: *ref}); err == nil {
			a.Grants = b
		}
	}
	data, err := json.Marshal(a)
	if err != nil {
		return nil
	}
	return data
}

// Attribution is the block without grants: what a later task minted on
// this turn's behalf inherits. Grants are per task and minted fresh.
func (a Authority) Attribution() json.RawMessage {
	type attribution struct {
		Requester AuthorityRequester `json:"requester"`
		Audience  AuthorityAudience  `json:"audience"`
		Via       *AuthorityVia      `json:"via,omitempty"`
	}
	raw, err := json.Marshal(attribution{a.Requester, a.Audience, a.Via})
	if err != nil {
		return nil
	}
	return raw
}

// AuthorityFromAttribution rebuilds a block from Attribution's output.
func AuthorityFromAttribution(raw json.RawMessage) (Authority, error) {
	var a Authority
	if err := json.Unmarshal(raw, &a); err != nil {
		return Authority{}, err
	}
	a.Grants = nil
	return a, nil
}

// BuildAuthority assembles the block for one turn. principal and subject are
// plaintext here; hashing is this function's job so no caller can forget it.
// rosterIDs are backend-native ids, pseudonymized likewise; entries with a
// principal mapping are recorded as mapped principals instead (gateway
// design: "mapped principals where the mapping exists, backend subjects
// where it doesn't").
func BuildAuthority(ps *Pseudonymizer, resolve func(string) string, principal, backend, subjectID, verifiedBy, conversation, kind string, rosterIDs []string, rosterComplete bool) Authority {
	roster := make([]string, 0, len(rosterIDs))
	complete := rosterComplete
	for _, id := range rosterIDs {
		if len(roster) >= rosterCap {
			complete = false
			break
		}
		entry := id
		if p := resolve(id); p != "" {
			entry = p
		}
		roster = append(roster, ps.Hash(entry))
	}
	return Authority{
		Requester: AuthorityRequester{
			Principal:  ps.Hash(principal),
			Backend:    backend,
			Subject:    AuditSubject(ps.Hash(subjectID)),
			VerifiedBy: verifiedBy,
		},
		Audience: AuthorityAudience{
			Conversation:   conversation,
			Kind:           kind,
			Roster:         roster,
			RosterComplete: complete,
		},
		Grants: json.RawMessage("null"),
	}
}

// mintCapability writes this task's root capability and returns the pinned
// reference.
//
// The JetStream handle is fetched per call rather than cached: it binds to the
// connection and does not survive a terminal rebuild (NR-2). The Minter
// publishes straight to the bucket's own subject and never binds the bucket,
// so the gateway holds exactly one grant on the capability path — publish under
// `$KV.cap.root.*` — and no read of any kind.
func (g *Gateway) mintCapability(ctx context.Context, taskID, delegate string) (*capability.Ref, error) {
	ref, err := g.capMinter().Mint(ctx, taskID, capability.Entry{
		Tier:     g.cfg.AuthorityTier,
		Scope:    g.cfg.AuthorityScope,
		Delegate: delegate,
	})
	if err != nil {
		return nil, err
	}
	return &ref, nil
}

// capMinter is the minter for the gateway's capability entries: signed with
// the capability signing seed when the operator mounts one
// (Config.CapSigningSeedFile), unsigned otherwise.
func (g *Gateway) capMinter() *capability.Minter {
	m := capability.NewMinter(g.client.JetStream())
	if g.cfg.CapSigningSeedFile != "" {
		m.WithSigner(capability.SeedFileSigner(g.cfg.CapSigningSeedFile))
	}
	return m
}
