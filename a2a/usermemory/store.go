package usermemory

import (
	"context"
	"errors"
	"time"
)

// The store contract per-user memory is kept behind: Hindsight on installs
// that run it, the gateway's own KV bucket on file-mode installs. The
// gateway owns everything above it (the scope from Classify, the deadline,
// the part's ids, caps and standing flag, the metric and the audit log);
// a store only stores.
//
// Every implementation holds to these:
//   - A store that has nothing yet for a scope (no bank, no key) answers
//     empty, (nil, nil), never an error: an error marks the turn's memory
//     unreachable.
//   - An error never carries a note's text, a tag or a response body.
//   - Concurrent writers are the store's to settle (a KV store uses
//     revision compare-and-set with a bounded retry); callers don't lock.

// Note is one stored memory as a store returns it.
type Note struct {
	// ID is the store's own stable id. List returns it and Forget takes it.
	// The gateway derives the part's short item id from it and dedupes by it.
	ID string
	// Shared says the note was filed for the team (SharedTag), not for the
	// person. The store sets it from the tag it filed the note under.
	Shared bool
	// Saved is when the note was filed, or zero if the store doesn't know.
	Saved time.Time
	// Text is the note itself.
	Text string
}

// WriterKind says who asked for a note to be kept.
type WriterKind string

const (
	// WriterAutoCapture is a turn's text kept without anyone asking. A
	// store without an extraction step may drop it.
	WriterAutoCapture WriterKind = "auto-capture"
	// WriterGatewayFact is a fact the gateway records about the person or
	// the conversation.
	WriterGatewayFact WriterKind = "gateway-fact"
	// WriterExplicit is something the person asked to have remembered.
	WriterExplicit WriterKind = "explicit"
)

// RetainItem is one note to keep.
type RetainItem struct {
	Kind WriterKind
	// Shared files it for the team instead of the person. The store refuses
	// it unless scope.MayWriteShared().
	Shared bool
	Text   string
	// Ref ties the note to the turn that produced it (its task id), so a
	// replayed write replaces rather than duplicates.
	Ref string
}

// Recaller reads the notes for a scope that bear on query.
type Recaller interface {
	// Recall returns notes under scope's recall tags that bear on query.
	// maxTokens is a hint (a KV store may read it as about 4 bytes a
	// token); the gateway caps what it carries either way. A store that
	// keeps one whole note per person may ignore query and return it all.
	Recall(ctx context.Context, scope Scope, query string, maxTokens int) ([]Note, error)
}

// Writer keeps notes for a scope.
type Writer interface {
	// Retain files items under scope, replacing by id where the store
	// derives one from Ref and Kind. A personal item needs scope.Personal()
	// and a shared one scope.MayWriteShared(); the store refuses the call
	// otherwise (ErrNotPermitted), whatever the gateway already checked.
	Retain(ctx context.Context, scope Scope, items []RetainItem) error
}

// Target is whose notes an edit names.
type Target int

const (
	// TargetPersonal is the notes filed under scope's user tag.
	TargetPersonal Target = iota
	// TargetShared is the team's notes (SharedTag).
	TargetShared
)

// ErrNotPermitted is a store's refusal of a write or edit the scope may not
// make. It carries no note, tag or id.
var ErrNotPermitted = errors.New("user memory: not permitted for this scope")

// Editor backs the explicit list and forget operations.
type Editor interface {
	// List returns every note filed for target: the person's needs
	// scope.Personal(); the team's needs only a scope that recalls them
	// (RecallTags includes SharedTag), since listing is a read.
	List(ctx context.Context, scope Scope, target Target) ([]Note, error)
	// Forget removes target's notes with these ids. The person's needs
	// scope.Personal() and the team's scope.MayWriteShared(). The store
	// checks each id is filed under target's tag and refuses any that
	// isn't. An empty ids forgets nothing.
	Forget(ctx context.Context, scope Scope, target Target, ids []string) error
	// ForgetAll removes every note filed for scope's person, and needs
	// scope.Personal(). It is its own method so that an empty Forget can
	// never mean "everything", and it has no shared form: the team's notes
	// are removed one id at a time, never all at once.
	ForgetAll(ctx context.Context, scope Scope) error
}

// Store is a complete per-user memory store.
type Store interface {
	Recaller
	Writer
	Editor
}
