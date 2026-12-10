package gateway

import (
	"context"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// A turn that hands the ask to cards ends with its terminal entry marked
// (InjectEntry.Cards), so the door's caller can tell the acknowledgement
// from an answer; a turn that answers itself ends with no mark. The
// conversation's posts are the same either way.
func TestInjectMarksTheTerminalOfATurnThatHandedTheAskToCards(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name    string
		handOff bool
	}{
		{"handed off", true},
		{"answered", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := startInjectRig(t)
			key := "case-handoff-" + map[bool]string{true: "cards", false: "answer"}[tc.handOff]
			reply := r.inject(t, key, injectTestAuthor, "why is inference-gpu pending?")
			origin := r.awaitTask(t, "platform")
			exec := r.execFor(t, origin, "platform")
			ctx := context.Background()
			if tc.handOff {
				if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactHandoff, Parts: []lib.Part{{Kind: "text", Text: lib.HandoffCards}}}); err != nil {
					t.Fatal(err)
				}
			}
			completeTask(t, exec, "reviewing inference-gpu.")

			var entries []InjectEntry
			after := 0
			deadline := time.Now().Add(30 * time.Second)
			var terminal *InjectEntry
			for time.Now().Before(deadline) && terminal == nil {
				page := r.conversation(t, reply.Conversation, after, reply.TaskID, injectTestWait)
				entries = append(entries, page.Entries...)
				after = page.LastSeq
				for i := range page.Entries {
					if page.Entries[i].Kind == InjectEntryTerminal && page.Entries[i].TaskID == reply.TaskID {
						terminal = &page.Entries[i]
					}
				}
			}
			if terminal == nil {
				t.Fatal("no terminal entry for the turn")
			}
			if terminal.Cards != tc.handOff {
				t.Fatalf("terminal entry cards = %v, want %v", terminal.Cards, tc.handOff)
			}
			if posts := entryTexts(entries, InjectEntryPost); len(posts) == 0 || posts[len(posts)-1] != "reviewing inference-gpu." {
				t.Fatalf("posts = %q, want the turn's result posted either way", posts)
			}
			// The mark is taken with the terminal: the record keeps none.
			if rec, _ := r.g.reg.Get(ctx, reply.Conversation); rec != nil {
				for _, ref := range rec.Tasks {
					if ref.CardsPending {
						t.Fatalf("task %s still marked on the record after its terminal", ref.ID)
					}
				}
			}
		})
	}
}

// Only a backend that takes the mark gets it: a chat conversation's record
// is not marked, and its adapter is told nothing.
func TestAChatConversationTakesNoHandOffMark(t *testing.T) {
	t.Parallel()
	r := startLineAnsweringRig(t)
	if r.g.marksHandOffs("discord:g1/handoff-mark") {
		t.Fatal("a chat conversation is marked for hand-offs")
	}
	if !r.g.marksHandOffs(consoleKeyPrefix + "handoff-mark") {
		t.Fatal("a console conversation is not marked for hand-offs")
	}
}
