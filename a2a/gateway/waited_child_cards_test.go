package gateway

import (
	"context"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// handOffWith publishes lib.ArtifactHandoff with text as its part, as the
// hermes-bridge does ahead of a terminal.
func handOffWith(t *testing.T, exec *lib.TaskExecution, text string) {
	t.Helper()
	if err := exec.PublishArtifact(context.Background(), lib.Artifact{
		ArtifactID: "a-h", Name: lib.ArtifactHandoff, Parts: []lib.Part{{Kind: "text", Text: text}},
	}); err != nil {
		t.Fatal(err)
	}
}

// postsOf counts the room's posts that carry text.
func postsOf(r *rig, text string) int {
	n := 0
	for _, p := range r.adapter.postTexts() {
		if strings.Contains(p, text) {
			n++
		}
	}
	return n
}

// notifyReport posts report into conv through the real Slack notifier, as
// the kanban notifier's chat.notify post of a card's report does.
func notifyReport(t *testing.T, r *rig, conv, report string) {
	t.Helper()
	rec, err := r.g.reg.Get(context.Background(), conv)
	if err != nil || rec == nil {
		t.Fatalf("record: %v", err)
	}
	n, err := NewSlackNotifier(&fakeNotifyPoster{}, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	n.SetConversations(r.g.Conversations(r.adapter))
	if got := serveJSON(t, n, lib.NotifyRequest{Text: report, Conversation: conv, ContextID: rec.ContextID, Report: true}); got.Error != "" {
		t.Fatalf("notify reply = %+v, want a post", got)
	}
}

// A session's delegated child whose answer is its cards' reports alone
// (lib.HandoffCardsReported) has those reports posted by the kanban
// notifier, so the relay does not post its answer as well: the room reads
// it once whichever arrives first, and the session's wake still reads it,
// with no cards-pending note (#10338).
func TestAWaitedChildsCardAnswerPostsOnce(t *testing.T) {
	t.Parallel()
	const report = "card report: np-quartz-7 is at 92%"
	for _, order := range []string{"notifier first", "relay first"} {
		t.Run(order, func(t *testing.T) {
			t.Parallel()
			r, spawn := startRigWithSpawner(t)
			conv := "slack:C1/t-once-" + strings.ReplaceAll(order, " ", "-")
			_, _, child := delegated(t, r, spawn, conv, "")
			cexec := r.execFor(t, child, targetPlatform)
			if order == "notifier first" {
				notifyReport(t, r, conv, report)
			}
			handOffWith(t, cexec, lib.HandoffCardsReported)
			completeTask(t, cexec, report)
			waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
			if order == "relay first" {
				if got := postsOf(r, report); got != 0 {
					t.Fatalf("the relay posted the child's answer (%d posts): %v", got, r.adapter.postTexts())
				}
				notifyReport(t, r, conv, report)
			}
			if got := postsOf(r, report); got != 1 {
				t.Fatalf("the report posted %d times, want once: %v", got, r.adapter.postTexts())
			}
			wake := r.awaitTask(t, spawn.calls()[1].Session)
			got := envText(t, wake)
			if !strings.Contains(got, report) {
				t.Fatalf("wake text = %q, want the child's answer", got)
			}
			if strings.Contains(got, wakeCardsPendingNote) {
				t.Fatalf("wake text = %q, want no cards-pending note: the cards settled", got)
			}
		})
	}
}

// Pass-through: a child whose executor did not say its cards reported posts
// its answer as before, whatever else the handoff artifact says.
func TestAChildsAnswerPostsUnlessItsCardsReported(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name, handoff string
	}{
		{"no handoff", ""},
		{"cards pending", lib.HandoffCards},
		{"an unknown part", "cards-somewhere"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			r, spawn := startRigWithSpawner(t)
			conv := "slack:C1/t-posts-" + strings.ReplaceAll(tc.name, " ", "-")
			_, _, child := delegated(t, r, spawn, conv, "")
			cexec := r.execFor(t, child, targetPlatform)
			if tc.handoff != "" {
				handOffWith(t, cexec, tc.handoff)
			}
			completeTask(t, cexec, "fleet is green")
			waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
			if got := postsOf(r, "fleet is green"); got != 1 {
				t.Fatalf("the child's answer posted %d times, want once: %v", got, r.adapter.postTexts())
			}
		})
	}
}

// cardsReportedPost holds back a delegated child's answer on a chat or
// inject conversation alone, and only when its executor said so.
func TestCardsReportedPost(t *testing.T) {
	for _, tc := range []struct {
		name, conv, role string
		reported         bool
		want             bool
	}{
		{"slack child", "slack:C1/1.2", taskRoleChild, true, true},
		{"google chat child", "gchat:spaces/A/threads/B", taskRoleChild, true, true},
		{"inject child", "inject:eval-1", taskRoleChild, true, true},
		{"not reported", "slack:C1/1.2", taskRoleChild, false, false},
		{"console child", "console:tab-1", taskRoleChild, true, false},
		{"a session turn", "slack:C1/1.2", "", true, false},
		{"a wake", "slack:C1/1.2", taskRoleWake, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := &SessionRecord{Key: tc.conv}
			if got := cardsReportedPost(rec, TaskRef{Role: tc.role}, &relayState{cardsReported: tc.reported}); got != tc.want {
				t.Fatalf("cardsReportedPost = %v, want %v", got, tc.want)
			}
		})
	}
}

// foldCardsReported reads the part off a folded task, for a terminal a
// replay found.
func TestFoldCardsReported(t *testing.T) {
	for _, tc := range []struct {
		name string
		arts []lib.Artifact
		want bool
	}{
		{"no handoff", nil, false},
		{"cards pending", []lib.Artifact{{Name: lib.ArtifactHandoff, Parts: []lib.Part{{Kind: "text", Text: lib.HandoffCards}}}}, false},
		{"cards reported", []lib.Artifact{{Name: lib.ArtifactHandoff, Parts: []lib.Part{{Kind: "text", Text: lib.HandoffCardsReported}}}}, true},
		{"another artifact", []lib.Artifact{{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: lib.HandoffCardsReported}}}}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := foldCardsReported(&lib.Task{Artifacts: tc.arts}); got != tc.want {
				t.Fatalf("foldCardsReported = %v, want %v", got, tc.want)
			}
		})
	}
}
