// Package usermemory decides, for one turn on the A2A gateway, whose
// conversational memory the turn may read and write: one person's private
// memory, the shared memory everyone reads, or nothing. The gateway is the
// only place this is decided, because it is the only component that holds
// the verified requester and the conversation's audience; a session pod never
// sees either, and gets no grant to the memory service (#6538).
//
// The states and the rule that missing or shared identity never falls back
// to a shared bucket are the Hermes provider's (kube_agents_memory, see
// docs/designs/memory.md, "Failing closed across session states"), so a
// person keeps the same memories when the front door moves to sessions.
package usermemory

import (
	"crypto/sha256"
	"encoding/hex"
	"regexp"
	"strings"
)

const (
	// UserTagPrefix opens a personal memory's scope tag, as the Hermes
	// provider writes it (config_schema.py USER_TAG_PREFIX).
	UserTagPrefix = "user:"
	// SharedTag scopes memory every person and agent may read.
	SharedTag = "scope:shared"

	// audienceDM is the authority block's audience kind for a direct
	// conversation with one person.
	audienceDM = "dm"
	// audienceGroup is its kind for a shared space.
	audienceGroup = "group"

	// defaultIdentity is the placeholder the Hermes provider reads as no
	// identity (session.py initialize); it is never a person here either.
	defaultIdentity = "default"

	// userDigestLen is how many hex characters of the raw identity's SHA-256
	// end a sanitized id: what keeps two identities whose readable halves
	// collide apart (sanitize_user_id).
	userDigestLen = 12

	// injectConversationPrefix, injectBackendName, and injectVerifierName
	// identify a turn arriving through the eval-only inject door, the sole
	// door AllowInjectEvalAttribution may exempt from sharedCredential.
	injectConversationPrefix = "inject:"
	injectBackendName        = "inject"
	injectVerifierName       = "inject-bearer"
)

// sharedConversationPrefixes, sharedBackends and sharedVerifiers name the
// doors whose credential is shared across callers, so a caller's name there
// is self-asserted and is not a person: the console door's grant, and the
// inject and static-bearer A2A doors. They are the Hermes bridge's
// hasSharedPrincipal set (a2a/hermes-bridge/route.go), which decides the same
// question for the platform route today.
var (
	sharedConversationPrefixes = []string{"console:", "inject:"}
	sharedBackends             = map[string]bool{"console": true, "inject": true, "a2a": true}
	sharedVerifiers            = map[string]bool{"nats-grant": true, "inject-bearer": true, "a2a-bearer": true}
)

// unsafeRun, dashRun and trimmedSet are sanitize_user_id's three steps: a run
// of characters outside [A-Za-z0-9_-] becomes one dash, a run of dashes
// becomes one, and leading or trailing dashes and underscores go.
var (
	unsafeRun  = regexp.MustCompile(`[^A-Za-z0-9_-]+`)
	dashRun    = regexp.MustCompile(`-{2,}`)
	trimmedSet = "-_"
)

// State is a turn's memory state.
type State string

const (
	// StateAttributed: a direct conversation with one verified person.
	// Personal and shared memory, read and write.
	StateAttributed State = "attributed"
	// StateSharedSpace: a group conversation. Shared memory only; a
	// personal request is refused with the shared-space notice.
	StateSharedSpace State = "shared-space"
	// StateUnattributable: a person is speaking but can't be told apart:
	// a shared-credential door, no principal, an audience that isn't a DM,
	// or more than one author. Shared memory only; a personal request is
	// refused with the no-identity notice.
	StateUnattributable State = "unattributable"
	// StateUnattended: a scheduled run with no person. Shared memory only.
	StateUnattended State = "unattended"
	// StateWake: a session woken by a finished child. It carries another
	// agent's output, not a new message, so it neither recalls nor writes.
	StateWake State = "wake"
	// StateProfileChild: a task delegated to a profile. No conversational
	// memory at all.
	StateProfileChild State = "profile-child"
)

// Reason says why personal memory is off in a state that has none.
type Reason string

const (
	ReasonNone             Reason = ""
	ReasonGroup            Reason = "group"
	ReasonSharedCredential Reason = "shared-credential" // #nosec G101 -- a scope reason name, not a credential
	ReasonNoIdentity       Reason = "no-identity"
	ReasonAudience         Reason = "audience-not-dm"
	ReasonMultipleAuthors  Reason = "multiple-authors"
	ReasonNoPerson         Reason = "no-person"
)

// TurnKind is what started the turn.
type TurnKind int

const (
	// turnUnset is the zero value: a Turn built without a Kind. It is
	// reserved so that an omitted Kind fails closed instead of reading as
	// a person's message.
	turnUnset TurnKind = iota
	// TurnHuman is a person's message.
	TurnHuman
	// TurnWake is a session woken by a finished child.
	TurnWake
	// TurnChild is a task delegated to a profile.
	TurnChild
	// TurnScheduled is a scheduled run.
	TurnScheduled
)

// Author is one person on a turn, as the gateway's task history records
// them (TaskRequester: the backend and the pseudonymized subject).
type Author struct {
	Backend string
	Subject string
}

// Turn is what the classifier reads: the turn's kind, its authority block's
// requester and audience, and every author it carries.
type Turn struct {
	Kind TurnKind
	// Principal is authority.requester.principal (hmac:<32 hex>).
	Principal  string
	Backend    string
	VerifiedBy string
	// Conversation is authority.audience.conversation, the session key.
	Conversation string
	// AudienceKind is authority.audience.kind ("dm" or "group").
	AudienceKind string
	// Requester is the person who sent the message.
	Requester Author
	// SteerAuthors are everyone who steered the turn while it ran.
	SteerAuthors []Author
	// AuthorsOverflow marks a turn whose steer authors outgrew the record,
	// so the full set isn't known.
	AuthorsOverflow bool
	// AllowInjectEvalAttribution opts an eval-only inject door turn into
	// per-user personal attribution when the gateway's inject door is armed
	// and the caller resolved through A2A_INJECT_PRINCIPAL_MAP to an eval:
	// identity. Must stay false on every customer door; even when true,
	// console:, a2a, and any non-inject signal still fail closed.
	AllowInjectEvalAttribution bool
}

// Scope is the classifier's answer for one turn.
type Scope struct {
	State State
	// Reason says why personal memory is off; empty when attributed.
	Reason Reason
	// UserTag is the person's scope tag; set only when attributed.
	UserTag string
}

// Classify decides a turn's memory scope. It fails closed: anything it can't
// attribute to one verified person in a direct conversation gets no
// personal memory, and nothing ever falls back to a shared or default
// person.
func Classify(t Turn) Scope {
	switch t.Kind {
	case TurnHuman:
	case TurnWake:
		return Scope{State: StateWake, Reason: ReasonNoPerson}
	case TurnScheduled:
		return Scope{State: StateUnattended, Reason: ReasonNoPerson}
	default:
		return Scope{State: StateProfileChild, Reason: ReasonNoPerson}
	}
	audience := strings.TrimSpace(t.AudienceKind)
	if audience == audienceGroup {
		return Scope{State: StateSharedSpace, Reason: ReasonGroup}
	}
	if sharedCredential(t) {
		return Scope{State: StateUnattributable, Reason: ReasonSharedCredential}
	}
	principal := strings.TrimSpace(t.Principal)
	tag := UserTag(principal)
	// No principal, the provider's placeholder, or no conversation to scope
	// the turn to (the bridge records an identity only with one) is no
	// identity.
	if tag == "" || principal == defaultIdentity || strings.TrimSpace(t.Conversation) == "" {
		return Scope{State: StateUnattributable, Reason: ReasonNoIdentity}
	}
	// An audience the gateway didn't name as a DM (empty, or a kind added
	// later) is not assumed to be one.
	if audience != audienceDM {
		return Scope{State: StateUnattributable, Reason: ReasonAudience}
	}
	if t.AuthorsOverflow {
		return Scope{State: StateUnattributable, Reason: ReasonMultipleAuthors}
	}
	for _, a := range t.SteerAuthors {
		if a != t.Requester {
			return Scope{State: StateUnattributable, Reason: ReasonMultipleAuthors}
		}
	}
	return Scope{State: StateAttributed, UserTag: tag}
}

// Personal reports whether the scope reads and writes a person's memory.
func (s Scope) Personal() bool { return s.State == StateAttributed && s.UserTag != "" }

// Shared reports whether the scope may read and write shared conversational
// memory. Wakes, profile children, and unknown or malformed attributed scopes
// return false.
func (s Scope) Shared() bool {
	switch s.State {
	case StateAttributed:
		return s.UserTag != ""
	case StateSharedSpace, StateUnattributable, StateUnattended:
		return true
	default:
		return false
	}
}

// RecallTags is what a recall for this scope may match (any of them, with
// untagged memories excluded): the person's tag and the shared tag when
// attributed, the shared tag in the other states a person or schedule can
// be in, and nothing for wakes and profile children.
func (s Scope) RecallTags() []string {
	switch s.State {
	case StateAttributed:
		if s.UserTag == "" {
			return nil
		}
		return []string{s.UserTag, SharedTag}
	case StateSharedSpace, StateUnattributable, StateUnattended:
		return []string{SharedTag}
	default:
		return nil
	}
}

func sharedCredential(t Turn) bool {
	conv := strings.TrimSpace(t.Conversation)
	backend := strings.TrimSpace(t.Backend)
	verifiedBy := strings.TrimSpace(t.VerifiedBy)
	if t.AllowInjectEvalAttribution &&
		strings.HasPrefix(conv, injectConversationPrefix) &&
		backend == injectBackendName &&
		verifiedBy == injectVerifierName {
		return false
	}
	for _, p := range sharedConversationPrefixes {
		if strings.HasPrefix(conv, p) {
			return true
		}
	}
	return sharedBackends[backend] || sharedVerifiers[verifiedBy]
}

// UserTag is a person's scope tag for an identity, "" for none.
func UserTag(identity string) string {
	id := SanitizeUserID(identity)
	if id == "" {
		return ""
	}
	return UserTagPrefix + id
}

// SanitizeUserID is the Hermes provider's sanitize_user_id, byte for byte:
// the identity with every run of characters outside [A-Za-z0-9_-] collapsed
// to one dash, then a 12-hex SHA-256 digest of the raw (space-trimmed)
// identity. The tag is the whole isolation boundary in the memory bank, and
// memories already there were filed under the Python function's output, so
// any divergence silently splits one person into two or merges two into one.
// testdata/user_tags.json pins both implementations to the same outputs. An
// empty identity yields "", which callers read as no identity.
func SanitizeUserID(identity string) string {
	raw := strings.TrimFunc(identity, isPythonSpace)
	if raw == "" {
		return ""
	}
	cleaned := unsafeRun.ReplaceAllString(raw, "-")
	cleaned = strings.Trim(dashRun.ReplaceAllString(cleaned, "-"), trimmedSet)
	sum := sha256.Sum256([]byte(raw))
	digest := hex.EncodeToString(sum[:])[:userDigestLen]
	if cleaned == "" {
		return digest
	}
	return cleaned + "_" + digest
}

// isPythonSpace is Python's str.isspace for one character, which
// str.strip() trims by: Unicode whitespace plus the ASCII information
// separators (U+001C to U+001F) that Go's unicode.IsSpace leaves out.
func isPythonSpace(r rune) bool {
	switch {
	case r >= 0x1c && r <= 0x1f:
		return true
	case r == 0x85 || r == 0xa0 || r == 0x1680:
		return true
	case r >= 0x2000 && r <= 0x200a:
		return true
	case r == 0x2028 || r == 0x2029 || r == 0x202f || r == 0x205f || r == 0x3000:
		return true
	}
	return r == ' ' || (r >= '\t' && r <= '\r')
}
