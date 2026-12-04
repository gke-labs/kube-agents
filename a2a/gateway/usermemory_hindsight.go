package gateway

import (
	"context"
	"errors"
	"time"

	"github.com/gke-labs/kube-agents/a2a/memory"
	"github.com/gke-labs/kube-agents/a2a/usermemory"
)

// hindsightRecaller is the slice of the Hindsight client recall needs.
type hindsightRecaller interface {
	RecallScoped(ctx context.Context, bankID string, q memory.RecallQuery) ([]memory.HindsightRecallResult, error)
}

// hindsightUserMemory is per-user memory kept in Hindsight's conversational
// bank. It implements usermemory.Recaller; retain and the explicit
// operations come with their own changes.
type hindsightUserMemory struct {
	c hindsightRecaller
}

var _ usermemory.Recaller = hindsightUserMemory{}

// Recall queries the bank under scope's recall tags, matching any of them
// strictly. A bank that doesn't exist yet (nothing was ever retained on
// this install) is empty, not an outage.
func (h hindsightUserMemory) Recall(ctx context.Context, scope usermemory.Scope, query string, maxTokens int) ([]usermemory.Note, error) {
	res, err := h.c.RecallScoped(ctx, userMemoryBank, memory.RecallQuery{Query: query, Tags: scope.RecallTags(), MaxTokens: maxTokens})
	if errors.Is(err, memory.ErrBankNotFound) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	notes := make([]usermemory.Note, 0, len(res))
	for _, r := range res {
		shared, ok := hindsightNoteShared(scope, r.Tags)
		if !ok {
			// No tag this scope may read: the scoped recall should never
			// have returned it, so it is dropped, not trusted.
			continue
		}
		notes = append(notes, usermemory.Note{ID: r.ID, Shared: shared, Saved: hindsightSaved(r.MentionedAt), Text: r.Text})
	}
	return notes, nil
}

// hindsightNoteShared says whether a note filed under tags is the team's
// (true) or the person's (false), and false for ok when it carries no tag
// scope may read. A note carrying both is the person's.
func hindsightNoteShared(scope usermemory.Scope, tags []string) (shared, ok bool) {
	personal, team := false, false
	for _, t := range tags {
		switch {
		case scope.UserTag != "" && t == scope.UserTag:
			personal = true
		case t == usermemory.SharedTag:
			team = true
		}
	}
	switch {
	case personal && scope.Personal():
		return false, true
	case team:
		return true, true
	default:
		return false, false
	}
}

// hindsightSaved is the date a Hindsight timestamp starts with, or zero
// when it doesn't start with one.
func hindsightSaved(ts string) time.Time {
	if len(ts) < len(time.DateOnly) {
		return time.Time{}
	}
	d, err := time.Parse(time.DateOnly, ts[:len(time.DateOnly)])
	if err != nil {
		return time.Time{}
	}
	return d
}
