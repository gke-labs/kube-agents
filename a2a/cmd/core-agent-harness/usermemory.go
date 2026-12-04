package main

import (
	"context"
	"errors"
	"strings"

	"github.com/go-steer/core-agent/v3/pkg/agent"
	"github.com/go-steer/core-agent/v3/pkg/memory"
	"github.com/go-steer/core-agent/v3/pkg/memory/memtools"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Per-user memory on a turn (#8071). The gateway decides what the person's
// turn may read and recalls it; the envelope carries the notes. Here they
// become a read-only core-agent memory backend, preloaded at turn start, so
// core-agent puts its own fenced, data-not-instructions block on the user
// message (never the system prompt, whose cache stays put). No memory tool
// is offered: a search could only return the notes already in that block,
// and the harness grant permits no memory tool. The harness has no path to
// the memory service itself: what the envelope holds is all a turn can
// recall.

const (
	// userMemoryNamespace and userMemoryPool name the one mount the notes
	// sit on: core-agent mounts are "agent" or "shared:<pool>".
	userMemoryNamespace = "kube-agents"
	userMemoryPool      = "notes"

	// userMemoryUnreachableNote and userMemoryNoMatchNote go ahead of the
	// message when the recall found nothing to preload, so the model never
	// has to guess whether "I don't remember" means memory is down.
	userMemoryUnreachableNote = "(Long-term memory about this person was unavailable for this turn. If you are asked what you remember, say memory is unavailable right now, not that you don't remember.)"
	userMemoryNoMatchNote     = "(Long-term memory: no saved notes matched this message.)"
)

// errTurnMemoryReadOnly refuses a write: saving and forgetting notes go
// through the gateway, not this turn's backend.
var errTurnMemoryReadOnly = errors.New("this turn's memory is read-only")

// turnMemoryBackend serves the turn's recalled notes. It answers every
// retrieve with the notes the gateway chose, which were already ranked
// against this message.
type turnMemoryBackend struct {
	items []memory.Item
}

func (b *turnMemoryBackend) Retrieve(_ context.Context, _ memory.ScopeMap, req memory.RetrieveRequest) ([]memory.Item, error) {
	n := len(b.items)
	if req.TopK > 0 && req.TopK < n {
		n = req.TopK
	}
	out := make([]memory.Item, n)
	for i := range n {
		out[i] = b.items[i].Clone()
	}
	return out, nil
}

func (b *turnMemoryBackend) Put(context.Context, memory.ScopeMap, memory.PutRequest) ([]memory.ConsolidationDelta, error) {
	return nil, errTurnMemoryReadOnly
}

func (b *turnMemoryBackend) Delete(context.Context, memory.ScopeMap, string) error {
	return errTurnMemoryReadOnly
}

func (b *turnMemoryBackend) ConsolidateConversation(context.Context, memory.ScopeMap, memory.ConversationRequest) ([]memory.ConsolidationDelta, error) {
	return nil, errTurnMemoryReadOnly
}

func (b *turnMemoryBackend) Close() error { return nil }

// userMemoryOptions turns the envelope's memory into the agent's options and
// a note to put ahead of the message. Nil memory is no options and no note.
func userMemoryOptions(um *lib.UserMemory) ([]agent.Option, string, error) {
	if um == nil {
		return nil, "", nil
	}
	switch um.Status {
	case lib.UserMemoryUnreachable:
		return nil, userMemoryUnreachableNote, nil
	case lib.UserMemoryNoMatch:
		return nil, userMemoryNoMatchNote, nil
	}
	if err := um.Validate(); err != nil {
		return nil, "", err
	}
	mount := memory.SharedMount(userMemoryNamespace, userMemoryPool, memory.AccessReadOnly)
	items := make([]memory.Item, 0, len(um.Items))
	for _, it := range um.Items {
		items = append(items, memory.Item{ID: it.ID, Mount: mount.Name, ReadOnly: true, Fact: userMemoryFact(it)})
	}
	router, err := memory.NewRouter(&turnMemoryBackend{items: items}, []memory.MountTemplate{mount})
	if err != nil {
		return nil, "", err
	}
	topK := min(len(items), memory.MaxTopK)
	return []agent.Option{agent.WithMemory(router, agent.MemorySettings{
		Preload:     agent.MemoryPreloadTurnStart,
		PreloadTopK: topK,
		// The notes are all in the preloaded block: nothing to search,
		// and nothing to write or drop here.
		DisabledTools: []string{memtools.RecallToolName, memtools.PersistToolName, memtools.ForgetToolName},
	})}, "", nil
}

// userMemoryFact is a note as the model reads it: whose it is and when it
// was saved, then the note.
func userMemoryFact(it lib.UserMemoryItem) string {
	var b strings.Builder
	b.WriteString("(")
	if it.Scope == lib.UserMemoryItemYou {
		b.WriteString("this person's note")
	} else {
		b.WriteString("team note")
	}
	if it.Saved != "" {
		b.WriteString(", saved ")
		b.WriteString(it.Saved)
	}
	b.WriteString(") ")
	b.WriteString(it.Text)
	return b.String()
}
