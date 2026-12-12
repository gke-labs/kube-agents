package gateway

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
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
		// byMark signals the cards by the executor's terminal mark (an
		// ask with no settle, cardsPending), as the platform agent does,
		// rather than by lib.ArtifactHandoff.
		byMark bool
	}{
		{"handed off", true, false},
		{"cards pending by the terminal mark", true, true},
		{"answered", false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := startInjectRig(t)
			key := strings.ReplaceAll("case-handoff-"+tc.name, " ", "-")
			reply := r.inject(t, key, injectTestAuthor, "why is inference-gpu pending?")
			origin := r.awaitTask(t, "platform")
			exec := r.execFor(t, origin, "platform")
			ctx := context.Background()
			switch {
			case tc.byMark:
				if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "reviewing inference-gpu."}}}); err != nil {
					t.Fatal(err)
				}
				markPart, err := chatmsg.MarkPart(chatmsg.Mark{Ask: "diagnose"})
				if err != nil {
					t.Fatal(err)
				}
				payload, err := json.Marshal(lib.StatusUpdate{TaskID: origin.TaskID, ContextID: origin.ContextID,
					Status: lib.TaskStatus{State: lib.StateCompleted, Message: &lib.Message{Role: "agent", MessageID: "msg-final-" + origin.TaskID, Parts: []lib.Part{markPart}}},
					Final:  true})
				if err != nil {
					t.Fatal(err)
				}
				env, err := lib.NewStatusUpdateEnvelope(lib.Party{Session: "platform", AgentType: "test-executor"},
					origin.TaskID, origin.ContextID, origin.CorrelationID, payload)
				if err != nil {
					t.Fatal(err)
				}
				if err := r.bus.Publish(ctx, lib.TaskEventsSubject("platform", origin.TaskID), env); err != nil {
					t.Fatal(err)
				}
			case tc.handOff:
				if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactHandoff, Parts: []lib.Part{{Kind: "text", Text: lib.HandoffCards}}}); err != nil {
					t.Fatal(err)
				}
				completeTask(t, exec, "reviewing inference-gpu.")
			default:
				completeTask(t, exec, "reviewing inference-gpu.")
			}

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

// Only a backend that takes the mark gets it: a chat conversation's backend
// takes none, and the inject door does.
func TestAChatConversationTakesNoHandOffMark(t *testing.T) {
	t.Parallel()
	r := startLineAnsweringRig(t)
	if r.g.observesHandOffs("discord:g1/handoff-mark") {
		t.Fatal("a chat conversation's backend takes the hand-off mark")
	}
	inj := startInjectRig(t)
	if !inj.g.observesHandOffs(injectKeyPrefix + "handoff-mark") {
		t.Fatal("the inject door does not take the hand-off mark")
	}
}

// The relay logs, for each completed turn, which sign of cards it carried,
// so a turn that filed a card but reads as neither can be found (#8908).
func TestTheRelayLogsACompletedTurnsHandOffRead(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawner(t)
	r.adapter.inbox <- InboundMessage{Conversation: "discord:g1/handoff-log", Kind: "group", AuthorID: "1001", MessageID: "hl-1", Text: "why is inference-gpu pending?"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	if err := exec.PublishArtifact(context.Background(), lib.Artifact{Name: lib.ArtifactHandoff, Parts: []lib.Part{{Kind: "text", Text: lib.HandoffCards}}}); err != nil {
		t.Fatal(err)
	}
	completeTask(t, exec, "reviewing inference-gpu.")
	waitFor(t, "the hand-off read logged", loggedContaining(r, "completed turn's hand-off read", origin.TaskID, "handoffArtifact=true", "toCards=true"))
}

// The mark rides only a completed terminal: a chain that handed off and then
// failed or was canceled ends unmarked, as the console frames its mark only on
// a completed terminal.
func TestInjectMarksOnlyACompletedTerminal(t *testing.T) {
	t.Parallel()
	adapter, err := NewInjectAdapter("127.0.0.1:0", injectTestToken, injectTestGrace, nil)
	if err != nil {
		t.Fatal(err)
	}
	key := injectKeyPrefix + "cards-states"
	for _, tc := range []struct {
		task  string
		state lib.TaskState
		want  bool
	}{
		{"task-done", lib.StateCompleted, true},
		{"task-failed", lib.StateFailed, false},
		{"task-canceled", lib.StateCanceled, false},
	} {
		adapter.TaskStarted(key, tc.task)
		adapter.TaskHandedOff(key, tc.task)
		adapter.TaskTerminal(key, tc.task, tc.state, TerminalFromExecutor, "")
	}
	entries, _, _ := adapter.snapshot(key, 0, "")
	got := map[string]bool{}
	for _, e := range entries {
		if e.Kind == InjectEntryTerminal {
			got[e.TaskID] = e.Cards
		}
	}
	if !got["task-done"] || got["task-failed"] || got["task-canceled"] {
		t.Fatalf("terminal cards = %v, want only the completed one marked", got)
	}
}

// The heal's path marks a hand-off too: a terminal the relay missed, found on
// the stream when the next turn arrives, carries the mark.
func TestTheHealMarksAHandOffTheRelayMissed(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	ctx := context.Background()
	reply := r.inject(t, "case-handoff-heal", injectTestAuthor, "why is inference-gpu pending?")
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactHandoff, Parts: []lib.Part{{Kind: "text", Text: lib.HandoffCards}}}); err != nil {
		t.Fatal(err)
	}
	completeTask(t, exec, "reviewing inference-gpu.")
	waitFor(t, "the turn released", func() bool {
		rec, _ := r.g.reg.Get(ctx, reply.Conversation)
		return rec != nil && rec.ActiveTask == nil
	})
	// As if the relay had missed the terminal: the next turn finds it on the
	// stream and heals it.
	putInjectRecord(t, r, reply.Conversation, func(rec *SessionRecord) {
		rec.ActiveTask = &ActiveTask{TaskID: origin.TaskID, CorrelationID: origin.CorrelationID}
		for i := range rec.Tasks {
			if rec.Tasks[i].ID == origin.TaskID {
				rec.Tasks[i].TerminalObserved = false
			}
		}
	})
	r.inject(t, "case-handoff-heal", injectTestAuthor, "and now?")
	waitFor(t, "a healed terminal marked", func() bool {
		entries, _, _ := r.adapter.snapshot(reply.Conversation, 0, "")
		n := 0
		for _, e := range entries {
			if e.Kind == InjectEntryTerminal && e.TaskID == origin.TaskID && e.Cards {
				n++
			}
		}
		return n >= 2
	})
}

// putInjectRecord edits conv's record on an inject rig under its lock.
func putInjectRecord(t *testing.T, r *injectRig, conv string, edit func(*SessionRecord)) {
	t.Helper()
	ctx := context.Background()
	l := r.g.lockSession(conv)
	l.Lock()
	defer l.Unlock()
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		t.Fatalf("record: %v %v", rec, err)
	}
	edit(rec)
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
}
