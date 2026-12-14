package capability

import "encoding/json"

// Reading a capability reference out of an envelope's `authority` block.
//
// This lives in the capability package rather than in either executor because
// there are two of them — the session executor (a2a/worker-adapter) and the
// Hermes bridge (a2a/hermes-bridge) — and a security parser with two copies is
// a security parser with two behaviours. It is deliberately NOT the gateway's
// AuthorityGrants type: importing the gateway into an executor would put the
// minter on the executor's dependency graph, and the only thing crossing the
// wire is the one field below.

// authorityGrants is the shape an executor reads out of the envelope.
type authorityGrants struct {
	Capability Ref `json:"capability"`
}

type authorityBlock struct {
	Grants *authorityGrants `json:"grants"`
	Via    *Via             `json:"via"`
}

// TriggerRequesterBackend is the requester backend of a task an unattended
// trigger started (the gateway's trigger ingress), which every task below it
// copies with the rest of its parent's attribution: a child or grandchild of
// a schedule's run names it too. The gateway writes it; the dispatcher reads
// it to keep a scheduled chain's children off the interactive reserve
// (#8864).
const TriggerRequesterBackend = "trigger"

// RequesterBackendFromAuthority reads the block's requester backend, "" when
// the block or its requester is absent. err is non-nil when the block
// doesn't parse.
func RequesterBackendFromAuthority(raw json.RawMessage) (string, error) {
	if len(raw) == 0 {
		return "", nil
	}
	// A block of its own, so a requester this can't read never fails the
	// other readers (RefFromAuthority, ViaFromAuthority) of the same block.
	var block struct {
		Requester *struct {
			Backend string `json:"backend"`
		} `json:"requester"`
	}
	if err := json.Unmarshal(raw, &block); err != nil {
		return "", err
	}
	if block.Requester == nil {
		return "", nil
	}
	return block.Requester.Backend, nil
}

// DepthFromAuthority reads a child submission's delegation depth (#9355):
// what the gateway stamped from its own record of the chain, 1 for a
// top-level task's child, 2 for a grandchild. A block that carries none (an
// older gateway's), carries less than 1, or doesn't parse reads as 1, the
// depth that gets no extra slot.
func DepthFromAuthority(raw json.RawMessage) int {
	if len(raw) == 0 {
		return 1
	}
	var block struct {
		Depth int `json:"depth"`
	}
	if err := json.Unmarshal(raw, &block); err != nil {
		return 1
	}
	return max(1, block.Depth)
}

// Via is the authority block's `via`: the task and session on whose request
// the gateway minted a child, and, for a child of an AgentProfile task, the
// parent's carried profile chain and its scope (#5686). The gateway alone
// writes it; the dispatcher reads it to re-check a profile parent's child.
type Via struct {
	TaskID  string `json:"taskId"`
	Session string `json:"session"`
	// WaitCards: the gateway's word that the executor holds this child's
	// turn while its cards run (#8909, gateway AuthorityVia.WaitCards).
	WaitCards    bool     `json:"waitCards,omitempty"`
	ProfileChain []string `json:"profileChain,omitempty"`
	Scope        Scope    `json:"scope,omitempty"`
}

// ViaFromAuthority reads the authority block's `via`, or nil when the block or
// its `via` is absent. err is non-nil when the block doesn't parse.
func ViaFromAuthority(raw json.RawMessage) (*Via, error) {
	if len(raw) == 0 {
		return nil, nil
	}
	var block authorityBlock
	if err := json.Unmarshal(raw, &block); err != nil {
		return nil, err
	}
	return block.Via, nil
}

// RefFromAuthority pulls the capability reference out of an envelope's
// authority block. present is false when the block carries no capability at
// all, which is the pre-arming gateway's envelope and the rollout window an
// executor's CapabilityOptional governs; err is non-nil when a block is there
// but does not parse, which is never a rollout state and always a refusal.
//
// "No capability at all" is three shapes, not one. `"grants": null` is what
// the pre-arming gateway emits and is the obvious one; `"grants": {}` and
// `"grants": {"capability": null}` both unmarshal to a non-nil Grants holding
// a zero Ref, and a Ref with no key names nothing. Reporting those as present
// sends the executor to spend a verifier round trip on Ref{}, which the
// verifier's fetch refuses as "the reference has no key" and Answer converges
// to a walk refusal -- so the task is rejected for the wrong rule, and in the
// CapabilityOptional window a block that carries no capability is refused
// where the comment above says it runs. Fail-closed either way, wrong name
// either way, so the key is what the question is asked against.
//
// A revision of zero is NOT folded in here. An unpinned reference is a
// reference, and it has its own refusal (Entry.Validate, "parent reference is
// not pinned to a revision") that says so precisely.
func RefFromAuthority(raw json.RawMessage) (ref Ref, present bool, err error) {
	if len(raw) == 0 {
		return Ref{}, false, nil
	}
	var block authorityBlock
	if err := json.Unmarshal(raw, &block); err != nil {
		return Ref{}, false, err
	}
	if block.Grants == nil || block.Grants.Capability.Key == "" {
		return Ref{}, false, nil
	}
	return block.Grants.Capability, true, nil
}
