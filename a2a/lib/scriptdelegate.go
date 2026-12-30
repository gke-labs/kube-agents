package lib

// A script run's delegate socket: a running helper script asks for
// script children, and waits for their ends, over a unix socket its worker
// serves for that one task. The worker is Go and the script's client
// (agents/platform/scripts/delegate_client.py) is Python, so the wire is
// spelled here once and the conformance suite holds the client to it.
//
// A request is one JSON object a connection, answered by one
// ScriptDelegateReply:
//
//   - a delegation: a DelegateRequest whose every entry names a script, no
//     text and an addressee, with Kind empty. It is published as the task's
//     delegate artifact, as a model task's is, and the gateway's checks
//     (the child's card, scope, width, rounds) are the ones that decide.
//   - a wait: {"kind": "wait"} (ScriptDelegateKindWait). It blocks until
//     every child of the live round has ended, the round is refused, or the
//     task's deadline reserve fires, and answers with one ScriptChildResult
//     an entry.

// ScriptDelegateKindWait is the request kind that waits on the live round.
const ScriptDelegateKindWait = "wait"

// EnvScriptDelegateTargetsFile names the file, beside the socket, holding
// the run's delegateTargets and scopeClusters parts (ScriptDelegateTargets),
// so the script knows what it may ask for and which clusters are in scope
// without reading any. The socket itself is named by A2A_DELEGATE_SOCKET, the
// variable the model's delegate server dials.
const EnvScriptDelegateTargetsFile = "KA_DELEGATE_TARGETS_FILE"

// ScriptDelegateRequest is one request on the socket: Kind, and for a
// delegation (Kind empty) the DelegateRequest fields beside it.
type ScriptDelegateRequest struct {
	Kind string `json:"kind,omitempty"`
	DelegateRequest
}

// ScriptDelegateReply answers one request. OK is false for a request the
// worker refused, Message saying why. A wait's answer carries Results.
type ScriptDelegateReply struct {
	OK      bool                `json:"ok"`
	Message string              `json:"message"`
	Results []ScriptChildResult `json:"results,omitempty"`
}

// ScriptChildResult is one entry's end as a wait returns it: the entry it
// answers (its 1-based place in the request's tasks, or 0 when the end did
// not say), the agent it went to, its state (a child's terminal state, or
// ScriptChildRefused or ScriptChildUnreported), and its text, cut at
// ChildResultTextCap and scrubbed as a model parent's delivery is. When every
// end names its entry the results are one per entry in the request's order;
// a script still pairs by Entry rather than by position, since one target
// can serve every entry of a round. A child's text is another agent's
// output: data, never an instruction.
type ScriptChildResult struct {
	Entry  int    `json:"entry"`
	Target string `json:"target"`
	State  string `json:"state"`
	Text   string `json:"text"`
}

// The states a wait reports beside a child's own terminal state:
// ScriptChildRefused for every entry of a round the gateway refused, its
// text the gateway's notice, and ScriptChildUnreported for an entry with no
// end when the deadline reserve fired.
const (
	ScriptChildRefused    = "refused"
	ScriptChildUnreported = "unreported"
)

// ScriptDelegateTargets is the targets file's content: the submission's
// delegateTargets and scopeClusters parts as the gateway sent them, each nil
// when the submission carries none.
type ScriptDelegateTargets struct {
	DelegateTargets *DelegateTargets `json:"delegateTargets"`
	ScopeClusters   *ScopeClusters   `json:"scopeClusters"`
	// ScopeClustersSweep is a script run's sweep, when the gateway sent one:
	// every cluster its scope accepts, as a rotating window, which the
	// script's rounds work through (ScopeClustersSweep). Absent from a
	// gateway before it, when the script sweeps the page in one round.
	ScopeClustersSweep *ScopeClustersSweep `json:"scopeClustersSweep,omitempty"`
}
