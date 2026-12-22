package usermemory

import (
	"context"
	"errors"
	"time"
)

// NoteScope names whether a conversational memory note belongs to one
// person's private store or to the shared store every turn may read.
type NoteScope string

const (
	// NoteScopePersonal stores a note private to one verified person.
	NoteScopePersonal NoteScope = "personal"
	// NoteScopeShared stores a note readable by attributed, shared-space,
	// unattributable, and unattended turns.
	NoteScopeShared NoteScope = "shared"
)

// Note is one stored conversational memory item.
type Note struct {
	ID        string    `json:"id"`
	Scope     NoteScope `json:"scope"`
	Text      string    `json:"text"`
	CreatedAt time.Time `json:"createdAt"`
	UpdatedAt time.Time `json:"updatedAt"`
}

// RecallResult holds the notes a turn's Scope is permitted to read and the
// Scope's State.
type RecallResult struct {
	Notes []Note
	State State
}

// Sentinel errors returned by Store implementations so callers can separate
// scope refusals, validation errors, and capacity bounds from transport errors.
var (
	// ErrPersonalUnavailable is returned when a personal memory operation is
	// attempted on a Scope that is not attributed to a verified person.
	ErrPersonalUnavailable = errors.New("personal memory is unavailable for this scope")
	// ErrSharedUnavailable is returned when a shared memory operation is
	// attempted on a Scope that carries no conversational memory (wakes,
	// profile children, or malformed scopes).
	ErrSharedUnavailable = errors.New("shared memory is unavailable for this scope")
	// ErrInvalidScope is returned when a caller passes an unrecognized NoteScope.
	ErrInvalidScope = errors.New("invalid note scope")
	// ErrEmptyNote is returned when Remember is called with empty or blank text.
	ErrEmptyNote = errors.New("memory note text is empty")
	// ErrEmptyQuery is returned when Forget is called with an empty or blank
	// query or ID.
	ErrEmptyQuery = errors.New("forget query or ID is empty")
	// ErrNoteTooLarge is returned when a single note exceeds the configured
	// byte limit.
	ErrNoteTooLarge = errors.New("memory note exceeds maximum byte length")
	// ErrNoteLimitReached is returned when a user or shared record already
	// holds the maximum number of notes.
	ErrNoteLimitReached = errors.New("memory note limit reached")
	// ErrRecordTooLarge is returned when the serialized record for a key
	// exceeds the configured maximum record size.
	ErrRecordTooLarge = errors.New("memory record exceeds maximum byte size")
	// ErrContended is returned when concurrent KV mutations exhaust the
	// optimistic concurrency retry budget.
	ErrContended = errors.New("memory record kept changing under concurrent writes")
	// ErrNilBucket is returned when no JetStream KeyValue handle is configured.
	ErrNilBucket = errors.New("user memory KV bucket is not configured")
)

// Store persists and retrieves per-user and shared conversational memory notes
// on the A2A gateway. Every implementation must fail closed on Scope: personal
// operations refuse any Scope that is not attributed to one verified person,
// and Recall never reads another person's key or any personal key outside
// StateAttributed.
type Store interface {
	// Recall returns the notes permitted for scope (personal + shared for
	// StateAttributed; shared only for StateSharedSpace, StateUnattributable,
	// and StateUnattended; nothing for StateWake, StateProfileChild, or
	// unknown states).
	Recall(ctx context.Context, scope Scope, query string) (RecallResult, error)
	// Remember saves a note in target, which must be NoteScopePersonal or
	// NoteScopeShared (otherwise ErrInvalidScope). Writing NoteScopePersonal
	// fails closed unless scope is attributed to a verified person.
	Remember(ctx context.Context, scope Scope, target NoteScope, text string) (Note, error)
	// Forget removes personal notes for scope matching queryOrID by exact ID
	// or case-insensitive substring match, returning the count removed.
	// Refuses any non-personal scope.
	Forget(ctx context.Context, scope Scope, queryOrID string) (int, error)
	// ForgetScoped removes notes in target, which must be NoteScopePersonal or
	// NoteScopeShared (otherwise ErrInvalidScope), matching queryOrID by exact
	// ID or case-insensitive substring match, returning the count removed.
	// Personal refuses non-personal scopes; shared requires a scope permitted
	// to touch shared memory.
	ForgetScoped(ctx context.Context, scope Scope, target NoteScope, queryOrID string) (int, error)
	// ForgetAll purges the user's entire personal memory entry for scope.
	// Refuses any non-personal scope and never touches shared notes.
	ForgetAll(ctx context.Context, scope Scope) error
	// List returns all personal notes stored for scope. Refuses any
	// non-personal scope.
	List(ctx context.Context, scope Scope) ([]Note, error)
	// ListScoped returns all notes stored in target, which must be
	// NoteScopePersonal or NoteScopeShared (otherwise ErrInvalidScope), for
	// scope.
	ListScoped(ctx context.Context, scope Scope, target NoteScope) ([]Note, error)
}
