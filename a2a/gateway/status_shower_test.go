package gateway

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// statusShowingAdapter is the fake as a backend that shows a task's status
// itself (StatusShower), as the Slack adapter does with Agent Sessions.
type statusShowingAdapter struct{ *fakeAdapter }

func (statusShowingAdapter) ShowsTaskStatus(string) bool { return true }

// A backend that shows a task's status itself gets no rolling line: no
// "⏳ submitted…" placeholder, no progress edit and no "✅ completed" edit,
// and the answer is the task's one post.
func TestAStatusShowingBackendGetsNoRollingLine(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerAdapter(t, "platform", 0, nil, func(a *fakeAdapter) Adapter {
		return statusShowingAdapter{a}
	})
	conv := "discord:g1/thread-lineless"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "d-1", Text: "do the thing"}

	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	for _, state := range []lib.TaskState{lib.StateSubmitted, lib.StateWorking} {
		if err := exec.PublishStatus(ctx, state, false); err != nil {
			t.Fatal(err)
		}
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress, Parts: []lib.Part{{Kind: "text", Text: "reading the fleet"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "the fleet is fine"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "result post", postedContaining(r, "the fleet is fine"))
	if posts := r.adapter.postTexts(); len(posts) != 1 {
		t.Fatalf("posts = %q, want the answer alone", posts)
	}
	for _, e := range r.adapter.editTexts() {
		if strings.Contains(e, "completed") || strings.Contains(e, "working") {
			t.Fatalf("edits = %q, want no rolling line", r.adapter.editTexts())
		}
	}
}

// With no line to put it on, a submission that never reached the bus is
// posted, so the ask does not go unanswered.
func TestAStatusShowingBackendGetsTheBusFailurePosted(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawnerAdapter(t, "platform", 0, nil, func(a *fakeAdapter) Adapter {
		return statusShowingAdapter{a}
	})
	deleteTasksStream(t, r.url)
	r.adapter.inbox <- InboundMessage{Conversation: "discord:g1/no-bus", Kind: "group", AuthorID: "1001", MessageID: "d-1", Text: "count me"}
	waitFor(t, "the bus failure posted", postedContaining(r, noticeBusUnreachable))
	if edits := r.adapter.editTexts(); len(edits) != 0 {
		t.Fatalf("edits = %q, want none: there is no line", edits)
	}
}

// Behind the mux, as a real install runs it (Slack beside the console), the
// answer is the owning backend's: a Slack conversation shows no line, a
// console one keeps it, and an unknown prefix keeps it.
func TestTheMuxAnswersStatusShowingForTheOwningBackend(t *testing.T) {
	mux, err := NewMultiAdapter("slack", "console", map[string]Adapter{
		"slack":   statusShowingAdapter{newFakeAdapter()},
		"console": newFakeAdapter(),
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if !mux.ShowsTaskStatus("slack:C1/1.0") {
		t.Error("a Slack conversation: want the status shown, no rolling line")
	}
	if mux.ShowsTaskStatus("console:abc") || mux.ShowsTaskStatus("discord:g/1") {
		t.Error("a console or unknown conversation: want the rolling line kept")
	}
	var _ StatusShower = mux
}

// stubDoor is a door that is never called: ShowsTaskStatus answers for a
// door's conversation without asking it.
type stubDoor struct{ SideDoor }

// The side door answers for the primary's conversations and keeps the line
// for its own: an A2A or inject caller reads the line's edits as data.
func TestTheSideDoorKeepsTheLineForItsDoors(t *testing.T) {
	s := &sideDoorAdapter{
		primary: statusShowingAdapter{newFakeAdapter()},
		doors:   []DoorSpec{{Name: "inject", Prefix: "inject:", Door: stubDoor{}}},
	}
	if !s.ShowsTaskStatus("slack:C1/1.0") {
		t.Error("the primary's conversation: want the status shown, no rolling line")
	}
	if s.ShowsTaskStatus("inject:case-1") {
		t.Error("a door's conversation: want the rolling line kept")
	}
	if (&sideDoorAdapter{primary: newFakeAdapter()}).ShowsTaskStatus("discord:g/1") {
		t.Error("a primary that shows no status: want the rolling line kept")
	}
}

// A setStatus error is said at Warn once per text, so a missing scope is one
// line rather than one per event.
func TestASessionErrorIsWarnedOnce(t *testing.T) {
	s := &SlackAdapter{}
	scope, other := errors.New("missing_scope"), errors.New("ratelimited")
	if !s.firstSessionError(scope) || s.firstSessionError(scope) {
		t.Error("missing_scope: want the first warned and the second not")
	}
	if !s.firstSessionError(other) {
		t.Error("a different error: want it warned too")
	}
	for i := range slackSessionsCap {
		s.firstSessionError(errors.New("transient " + strconv.Itoa(i)))
	}
	if !s.firstSessionError(errors.New("a new one past the bound")) {
		t.Error("past the bound: want a new error still warned")
	}
}

// The Slack adapter shows the status once Agent Sessions is wired, and keeps
// the line without it.
func TestSlackShowsTaskStatusWithAgentSessions(t *testing.T) {
	if (&SlackAdapter{sessionsAPI: slackSessionsClient{}}).ShowsTaskStatus("slack:dm/D1") {
		t.Error("a conversation with no thread gets no Agent Session: want the rolling line kept")
	}
	if !(&SlackAdapter{sessionsAPI: slackSessionsClient{}}).ShowsTaskStatus("slack:C1/1700000000.000100") {
		t.Error("with Agent Sessions: want the status shown, no rolling line")
	}
	if (&SlackAdapter{}).ShowsTaskStatus("slack:C1/1700000000.000100") {
		t.Error("without Agent Sessions: want the rolling line kept")
	}
}

// statusShowingProfileRig is a spawner rig on a status-showing backend
// whose session can delegate to a pinned cluster profile.
func statusShowingProfileRig(t *testing.T) (*rig, *fakeSpawner) {
	t.Helper()
	r, spawn := startRigWithSpawnerAdapter(t, "platform", 0, nil, func(a *fakeAdapter) Adapter {
		return statusShowingAdapter{a}
	})
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	r.g.cfg.ScopeFile = scope
	r.g.profiles.put("prod-east", &lib.AgentCard{Name: "prod-east", Parameters: clusterParams,
		ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}})
	return r, spawn
}

// A task delegated to a profile keeps its rolling line on a backend that
// shows task status itself (#6532): that status never carries a profile
// worker's progress, so without the line the room sees nothing from the
// child until its answer. The line moves with the child's events.
func TestAProfileChildKeepsItsLineOnAStatusShowingBackend(t *testing.T) {
	t.Parallel()
	r, spawn := statusShowingProfileRig(t)
	ctx := context.Background()
	exec, _, _ := sessionTurn(t, r, spawn, "discord:g1/t-profile-line", "why is prod unhappy?")
	if err := exec.PublishArtifact(ctx, delegateArtifactWithParameters(t, "prod-east", "diagnose prod", targetParams("p1", "us-east1", "prod"))); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the child's line", postedContaining(r, "(delegated to prod-east)"))
	var child *lib.Envelope
	waitFor(t, "the child's submission", func() bool {
		if got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"prod-east.>"); len(got) == 1 {
			child = got[0].env
			return true
		}
		return false
	})
	cexec := r.execFor(t, child, "prod-east")
	if err := cexec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the child's line at working", func() bool {
		for _, e := range r.adapter.editTexts() {
			if strings.Contains(e, "working") && strings.Contains(e, "(delegated to prod-east)") {
				return true
			}
		}
		return false
	})
	// Done, the line closes to the bare mark, not a "completed" header left
	// above the answer for good.
	if err := cexec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "prod is fine"}}}); err != nil {
		t.Fatal(err)
	}
	if err := cexec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	closed := withLineNote(lineDoneMark, "(delegated to prod-east)")
	waitFor(t, "the child's line closed to the bare mark", func() bool {
		return slices.Contains(r.adapter.editTexts(), closed)
	})
	for _, e := range r.adapter.editTexts() {
		if strings.Contains(e, "completed") {
			t.Fatalf("edits = %q, want the line closed to %q", r.adapter.editTexts(), closed)
		}
	}
}

// A profile child's progress carries the ask's kind as a mark-only chat
// message (the worker adapter's shape, #6536): its line still shows the
// progress text with the delegation note. (TestMarkOnlyProgressLaysNothingOut
// pins that the message lays nothing out.)
func TestAProfileChildsMarkOnlyProgressKeepsItsLineText(t *testing.T) {
	t.Parallel()
	r, spawn := statusShowingProfileRig(t)
	ctx := context.Background()
	exec, _, _ := sessionTurn(t, r, spawn, "discord:g1/t-profile-mark", "why is prod unhappy?")
	if err := exec.PublishArtifact(ctx, delegateArtifactWithParameters(t, "prod-east", "diagnose prod", targetParams("p1", "us-east1", "prod"))); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the child's line", postedContaining(r, "(delegated to prod-east)"))
	var child *lib.Envelope
	waitFor(t, "the child's submission", func() bool {
		if got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"prod-east.>"); len(got) == 1 {
			child = got[0].env
			return true
		}
		return false
	})
	cexec := r.execFor(t, child, "prod-east")
	if err := cexec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	markOnly := chatmsg.Message{Schema: chatmsg.Schema, Mark: &chatmsg.Mark{Ask: "investigate"}}
	if err := cexec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress, Parts: []lib.Part{{Kind: "text", Text: "checking the pods"}, chatPart(t, markOnly)}}); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the child's line showing the progress text", func() bool {
		for _, e := range r.adapter.editTexts() {
			if strings.Contains(e, "checking the pods") && strings.Contains(e, "(delegated to prod-east)") {
				return true
			}
		}
		return false
	})
}

// Only a single child a session turn delegates to a profile keeps a line
// where the backend shows task status itself: a child of a profile task
// would put a second live line beside its parent's.
func TestOnlyASessionTurnsProfileChildKeepsALine(t *testing.T) {
	t.Parallel()
	rec := &SessionRecord{Tasks: []TaskRef{{ID: "t-session"}, {ID: "t-profile", Tier: "read"}}}
	route := &profileRoute{Profile: "prod-east"}
	for _, tc := range []struct {
		name string
		ts   taskStart
		want bool
	}{
		{"a session turn's profile child", taskStart{Role: taskRoleChild, ParentTaskID: "t-session", Route: route}, true},
		{"a profile task's profile child", taskStart{Role: taskRoleChild, ParentTaskID: "t-profile", Route: route}, false},
		{"a child to platform", taskStart{Role: taskRoleChild, ParentTaskID: "t-session"}, false},
		{"a batch child", taskStart{Role: taskRoleChild, ParentTaskID: "t-session", Route: route, KeepActive: true}, false},
		{"a human turn", taskStart{Route: route}, false},
		{"a wake", taskStart{Role: taskRoleWake, ParentTaskID: "t-session"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := childKeepsLine(rec, tc.ts); got != tc.want {
				t.Fatalf("childKeepsLine = %v, want %v", got, tc.want)
			}
		})
	}
}

// A child delegated to platform keeps the backend's own status, as a
// platform task does: no line of its own.
func TestAPlatformChildGetsNoLineOnAStatusShowingBackend(t *testing.T) {
	t.Parallel()
	r, spawn := statusShowingProfileRig(t)
	ctx := context.Background()
	exec, _, _ := sessionTurn(t, r, spawn, "discord:g1/t-platform-line", "how is the fleet?")
	if err := exec.PublishArtifact(ctx, delegateArtifact(t, "platform", "check the fleet")); err != nil {
		t.Fatal(err)
	}
	child := r.awaitTask(t, "platform")
	// The delegating turn ends, as a session's does once it has delegated.
	if err := exec.PublishArtifact(ctx, lib.Artifact{ArtifactID: "a-r", Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "delegated to platform"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitParentTerminalRelayed(t, r, "delegated to platform")
	cexec := r.execFor(t, child, "platform")
	if err := cexec.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := cexec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "the fleet is fine"}}}); err != nil {
		t.Fatal(err)
	}
	if err := cexec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	// The child's end wakes its session; the relay takes a task's events in
	// order, so by the wake its working event has been through the relay.
	waitFor(t, "the session woken by the child's end", func() bool {
		rec, err := r.g.reg.Get(ctx, "discord:g1/t-platform-line")
		if err != nil || rec == nil || rec.ActiveTask == nil {
			return false
		}
		ref, ok := rec.TaskRefFor(rec.ActiveTask.TaskID)
		return ok && ref.Role == taskRoleWake
	})
	// The session turn's own line (sessionTurnKeepsLine) is the one line:
	// the child posts none and no edit lands on any other message.
	line := r.adapter.postsContaining("submitted")
	if len(line) != 1 {
		t.Fatalf("posts = %q, want the session turn's line alone, none for a platform child", r.adapter.postTexts())
	}
	for _, e := range r.adapter.editsCopy() {
		if e.MessageID != line[0].MessageID {
			t.Fatalf("edit %q on %s, want edits on the session turn's line %s alone", e.Text, e.MessageID, line[0].MessageID)
		}
	}
}

// postsContaining is every post whose text contains needle, in order.
func (a *fakeAdapter) postsContaining(needle string) []fakePost {
	a.mu.Lock()
	defer a.mu.Unlock()
	var out []fakePost
	for _, p := range a.posts {
		if strings.Contains(p.Text, needle) {
			out = append(out, p)
		}
	}
	return out
}

// editsCopy is every edit the adapter received, in order.
func (a *fakeAdapter) editsCopy() []fakePost {
	a.mu.Lock()
	defer a.mu.Unlock()
	return append([]fakePost(nil), a.edits...)
}

// A turn on the conversation's own session pod keeps its rolling line on a
// backend that shows task status itself (#10339): it is posted before the
// submission reaches the bus, so the room sees the ask taken while the
// session reads, moves with the turn's events, and closes to the bare mark
// once the answer posts. The answer is posted once, below the line, and the
// line is edited in place, never posted again.
func TestASessionTurnKeepsItsLineOnAStatusShowingBackend(t *testing.T) {
	t.Parallel()
	r, spawn := statusShowingProfileRig(t)
	ctx := context.Background()
	exec, _, _ := sessionTurn(t, r, spawn, "discord:g1/t-session-line", "is prod safe to upgrade?")
	// On the room before the session's first event: sessionTurn returns once
	// the submission is on the bus, and the line is posted before that.
	line := r.adapter.postsContaining("⏳ submitted…")
	if len(line) != 1 {
		t.Fatalf("posts = %q, want the session turn's line posted as it started", r.adapter.postTexts())
	}
	id := line[0].MessageID
	waitFor(t, "the session turn's line at working", func() bool {
		for _, e := range r.adapter.editsOf(id) {
			if strings.Contains(e, "working") {
				return true
			}
		}
		return false
	})
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "prod is safe to upgrade"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the line closed to the bare mark", func() bool {
		return slices.Contains(r.adapter.editsOf(id), lineDoneMark)
	})
	if answers := r.adapter.postsContaining("prod is safe to upgrade"); len(answers) != 1 || answers[0].MessageID == id {
		t.Fatalf("posts = %q, want the answer posted once, apart from the line", r.adapter.postTexts())
	}
	if posts := r.adapter.postTexts(); len(posts) != 2 {
		t.Fatalf("posts = %q, want the line and the answer alone", posts)
	}
	for _, e := range r.adapter.editsCopy() {
		if e.MessageID != id || strings.Contains(e.Text, "completed") {
			t.Fatalf("edits = %q, want edits on the line alone, closed to %q", r.adapter.editTexts(), lineDoneMark)
		}
	}
}

// A session turn that delegates to a profile closes its line to the bare
// mark when it ends, and the child posts a line of its own, so its hand-off
// line ("delegated to prod-east") still isn't posted (handOffOnly, #8908).
func TestASessionTurnsLineClosesWhenItDelegatesOnAStatusShowingBackend(t *testing.T) {
	t.Parallel()
	r, spawn := statusShowingProfileRig(t)
	ctx := context.Background()
	exec, _, _ := sessionTurn(t, r, spawn, "discord:g1/t-session-handoff", "is prod safe to upgrade?")
	line := r.adapter.postsContaining("⏳ submitted…")
	if len(line) != 1 {
		t.Fatalf("posts = %q, want the session turn's line", r.adapter.postTexts())
	}
	id := line[0].MessageID
	if err := exec.PublishArtifact(ctx, delegateArtifactWithParameters(t, "prod-east", "check prod's upgrade", targetParams("p1", "us-east1", "prod"))); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the child's line", postedContaining(r, "(delegated to prod-east)"))
	if err := exec.PublishArtifact(ctx, lib.Artifact{ArtifactID: "a-r", Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "delegated to prod-east"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the hand-off line held back", loggedContaining(r, "hand-off line not posted"))
	waitFor(t, "the session turn's line closed to the bare mark", func() bool {
		return slices.Contains(r.adapter.editsOf(id), lineDoneMark)
	})
	for _, p := range r.adapter.postTexts() {
		if strings.TrimSpace(p) == "delegated to prod-east" {
			t.Fatalf("posts = %q, want no hand-off line: the child's line names the delegation", r.adapter.postTexts())
		}
	}
	child := r.adapter.postsContaining("(delegated to prod-east)")
	if len(child) != 1 || child[0].MessageID == id {
		t.Fatalf("posts = %q, want one line for the child, apart from the session turn's", r.adapter.postTexts())
	}
	for _, e := range r.adapter.editsOf(id) {
		if strings.Contains(e, "completed") || strings.Contains(e, "delegated") {
			t.Fatalf("session line edits = %q, want it closed to %q", r.adapter.editsOf(id), lineDoneMark)
		}
	}
}

// Which tasks keep a line as session turns where the backend shows task
// status itself: a top-level turn on the conversation's own session pod, and
// nothing else.
func TestOnlyATurnOnTheOwnSessionPodKeepsASessionLine(t *testing.T) {
	t.Parallel()
	route := &profileRoute{Profile: "prod-east"}
	for _, tc := range []struct {
		name string
		ts   taskStart
		own  bool
		want bool
	}{
		{"a person's turn on the session pod", taskStart{}, true, true},
		{"a turn to the platform agent", taskStart{}, false, false},
		{"a top-level profile task", taskStart{Route: route}, false, false},
		{"a wake", taskStart{Role: taskRoleWake, ParentTaskID: "t-session"}, true, false},
		{"a child to platform", taskStart{Role: taskRoleChild, ParentTaskID: "t-session"}, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := sessionTurnKeepsLine(tc.ts, tc.own); got != tc.want {
				t.Fatalf("sessionTurnKeepsLine = %v, want %v", got, tc.want)
			}
		})
	}
}

// Under the debug display mode, which a Slack-only install runs (the
// operator sets the mode only with Google Chat on), a session turn's line
// still shows its state alone: the session's progress is its model's prose,
// and the line is edited on a change of state, not on each progress piece.
func TestASessionTurnsLineShowsNoProgressInDebugMode(t *testing.T) {
	t.Parallel()
	r, spawn := statusShowingProfileRig(t)
	r.g.cfg.DisplayMode = displayModeDebug
	ctx := context.Background()
	exec, _, _ := sessionTurn(t, r, spawn, "discord:g1/t-session-debug", "is prod safe to upgrade?")
	line := r.adapter.postsContaining("⏳ submitted…")
	if len(line) != 1 {
		t.Fatalf("posts = %q, want the session turn's line", r.adapter.postTexts())
	}
	id := line[0].MessageID
	waitFor(t, "the line at working", func() bool { return len(r.adapter.editsOf(id)) > 0 })
	for _, text := range []string{"I'll read the cluster first", "Handing this to the cluster agent"} {
		if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactProgress, Parts: []lib.Part{{Kind: "text", Text: text}}}); err != nil {
			t.Fatal(err)
		}
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "prod is safe to upgrade"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the line closed to the bare mark", func() bool {
		return slices.Contains(r.adapter.editsOf(id), lineDoneMark)
	})
	if got, want := r.adapter.editsOf(id), []string{statusLine(lib.StateWorking, ""), lineDoneMark}; !slices.Equal(got, want) {
		t.Fatalf("line edits = %q, want %q: the state alone, once per change", got, want)
	}
}

// sessionLineRig starts a session turn on a status-showing backend and
// returns its executor and its line's message id.
func sessionLineRig(t *testing.T, conv string) (*rig, *lib.TaskExecution, string) {
	t.Helper()
	r, exec, id, _ := sessionLineRigTask(t, conv)
	return r, exec, id
}

// sessionLineRigTask is sessionLineRig with the turn's task id.
func sessionLineRigTask(t *testing.T, conv string) (*rig, *lib.TaskExecution, string, string) {
	t.Helper()
	r, spawn := statusShowingProfileRig(t)
	exec, origin, _ := sessionTurn(t, r, spawn, conv, "is prod safe to upgrade?")
	line := r.adapter.postsContaining("⏳ submitted…")
	if len(line) != 1 {
		t.Fatalf("posts = %q, want the session turn's line", r.adapter.postTexts())
	}
	id := line[0].MessageID
	waitFor(t, "the line at working", func() bool { return len(r.adapter.editsOf(id)) > 0 })
	return r, exec, id, origin.TaskID
}

// A session turn's end that isn't an answer posts its notice on its own, as
// before the turn had a line, so it notifies (an edit raises none), and the
// line closes to the end's glyph alone rather than repeating the notice
// above it.
func TestASessionTurnsFailureAndRejectionPostTheirNoticeAndCloseTheLineToTheGlyph(t *testing.T) {
	t.Parallel()
	for _, state := range []lib.TaskState{lib.StateFailed, lib.StateRejected} {
		t.Run(string(state), func(t *testing.T) {
			t.Parallel()
			r, exec, id := sessionLineRig(t, "discord:g1/t-session-"+string(state))
			if err := exec.PublishStatus(context.Background(), state, true); err != nil {
				t.Fatal(err)
			}
			notice := terminalNotice(state, "")
			waitFor(t, "the notice posted", postedContaining(r, notice))
			waitFor(t, "the line closed to the glyph", func() bool {
				return slices.Contains(r.adapter.editsOf(id), terminalGlyph(state))
			})
			if n := len(r.adapter.postsContaining(notice)); n != 1 {
				t.Fatalf("posts = %q, want the notice once", r.adapter.postTexts())
			}
			for _, e := range r.adapter.editsOf(id) {
				if strings.Contains(e, string(state)) {
					t.Fatalf("line edits = %q, want no %s header above the notice", r.adapter.editsOf(id), state)
				}
			}
		})
	}
}

// The failure's notice posts whether or not the line's closing edit lands:
// it never waits on the line.
func TestASessionTurnsFailureNoticePostsWhenTheLineEditFails(t *testing.T) {
	t.Parallel()
	r, exec, id := sessionLineRig(t, "discord:g1/t-session-edit-fails")
	r.adapter.mu.Lock()
	r.adapter.failEdits = 1
	r.adapter.mu.Unlock()
	if err := exec.PublishStatus(context.Background(), lib.StateFailed, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the notice posted", postedContaining(r, terminalNotice(lib.StateFailed, "")))
	if slices.Contains(r.adapter.editsOf(id), terminalGlyph(lib.StateFailed)) {
		t.Fatalf("line edits = %q, want the closing edit lost", r.adapter.editsOf(id))
	}
}

// A session turn that delegated and then failed closes its line from the
// parent's entry, where the line moved when the child took the
// conversation, to the glyph, and posts its notice.
func TestASessionTurnThatFailsAfterDelegatingClosesItsLineToTheGlyph(t *testing.T) {
	t.Parallel()
	r, exec, id := sessionLineRig(t, "discord:g1/t-session-delegated-fails")
	ctx := context.Background()
	if err := exec.PublishArtifact(ctx, delegateArtifactWithParameters(t, "prod-east", "check prod", targetParams("p1", "us-east1", "prod"))); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the child's line", postedContaining(r, "(delegated to prod-east)"))
	if err := exec.PublishStatus(ctx, lib.StateFailed, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the notice posted", postedContaining(r, terminalNotice(lib.StateFailed, "")))
	waitFor(t, "the session line closed to the glyph", func() bool {
		return slices.Contains(r.adapter.editsOf(id), terminalGlyph(lib.StateFailed))
	})
}

// The requester's stop keeps its end: the line closes to "🛑 canceled" and
// the terminal posts no second "canceled" beside it.
func TestARequesterStopClosesASessionTurnsLineAsBefore(t *testing.T) {
	t.Parallel()
	conv := "discord:g1/t-session-stop"
	r, exec, id, taskID := sessionLineRigTask(t, conv)
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "stop-1", Text: "stop"}
	waitForRecord(t, r, conv, "the turn stopped", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(taskID)
		return ok && ref.Canceled
	})
	if err := exec.PublishStatus(context.Background(), lib.StateCanceled, true); err != nil {
		t.Fatal(err)
	}
	closed := terminalLine(lib.StateCanceled, "")
	waitFor(t, "the line closed canceled", func() bool {
		return slices.Contains(r.adapter.editsOf(id), closed)
	})
	if got := r.adapter.postsContaining(terminalNotice(lib.StateCanceled, "")); len(got) != 0 {
		t.Fatalf("posts = %q, want no canceled notice beside the line", r.adapter.postTexts())
	}
}

// Past the first-event grace with nothing on its stream (a pod that never
// started), the never-started notice posts on its own, and a session turn's
// line closes to its glyph, so no ⏳ is left above it.
func TestTheGraceClosesASessionTurnsLineToTheGlyph(t *testing.T) {
	t.Parallel()
	r, _ := statusShowingProfileRig(t)
	ctx := context.Background()
	conv := "discord:g1/t-session-grace"
	rec := seedTasklessDelegate(t, r, conv, startedNoticeAge)
	rec.ActiveTask.StatusMsgID = "msg-session-grace"
	rec.Tasks[0].StartedAt = time.Now().Add(-startedNoticeAge).UTC()
	rec.Tasks[0].SessionLine = true
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	r.g.mu.Lock()
	r.g.relays["task-never"] = &relayState{}
	r.g.mu.Unlock()
	r.g.reapOnce(ctx)
	if edits := r.adapter.editsOf("msg-session-grace"); !slices.Equal(edits, []string{lineNotStartedMark}) {
		t.Fatalf("line edits = %q, want the line closed to %q", edits, lineNotStartedMark)
	}
	if got := noticePosts(r.adapter, "task-never"); len(got) != 1 {
		t.Fatalf("posts = %q, want the never-started notice posted once", r.adapter.postTexts())
	}
}

// A profile task's line that closes after its own child took the
// conversation (the line kept on the parent's entry) closes to the bare
// mark on a backend that shows task status itself, as it does from the
// active task, not to a "completed" header. A chat thread never reaches
// this today (a profile child can't delegate while it is itself the
// thread's live child), so the record is seeded.
func TestAProfileParentsLineClosesToTheBareMarkOnAStatusShowingBackend(t *testing.T) {
	t.Parallel()
	r, _ := statusShowingProfileRig(t)
	ctx := context.Background()
	conv := "discord:g1/t-profile-parent-line"
	note := "(delegated to prod-east)"
	rec := &SessionRecord{
		Key: conv, ContextID: "ctx-profile-parent", Kind: "group", LastActivity: time.Now().UTC(),
		BusSession: "chat-otter-1", Addressee: "prod-west",
		ActiveTask: &ActiveTask{TaskID: "task-grandchild", CorrelationID: "corr-pp", SubmittedAt: time.Now().UTC()},
		Tasks: []TaskRef{
			{ID: "task-session", Addressee: "chat-otter-1", Requester: &TaskRequester{Backend: "discord", Subject: "s"}, Children: []string{"task-pp"}},
			{ID: "task-pp", Addressee: "prod-east", Tier: "read", Role: taskRoleChild, ParentTaskID: "task-session",
				StatusMsgID: "msg-pp", LineNote: note, Children: []string{"task-grandchild"}},
			{ID: "task-grandchild", Addressee: "prod-west", Tier: "read", Role: taskRoleChild, ParentTaskID: "task-pp", Lineless: true},
		},
	}
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	if err := r.g.reg.IndexTask(ctx, "task-pp", conv); err != nil {
		t.Fatal(err)
	}
	payload, err := messagePayload("compare", "task-pp", rec.ContextID)
	if err != nil {
		t.Fatal(err)
	}
	origin, err := lib.NewMessageEnvelope(gatewayParty, "task-pp", rec.ContextID, "corr-pp", payload, lib.WithTo(lib.Party{Session: "prod-east"}))
	if err != nil {
		t.Fatal(err)
	}
	pexec := r.execFor(t, origin, "prod-east")
	if err := pexec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "prod and west match"}}}); err != nil {
		t.Fatal(err)
	}
	if err := pexec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	closed := withLineNote(lineDoneMark, note)
	waitFor(t, "the profile task's line closed to the bare mark", func() bool {
		return slices.Contains(r.adapter.editsOf("msg-pp"), closed)
	})
	for _, e := range r.adapter.editsOf("msg-pp") {
		if strings.Contains(e, "completed") {
			t.Fatalf("line edits = %q, want it closed to %q", r.adapter.editsOf("msg-pp"), closed)
		}
	}
}

// A session turn whose submission never reaches the bus posts the bus
// failure on its own, so it notifies, and its line closes to the glyph, as
// the turn's other ends do on a backend that shows task status itself.
func TestASessionTurnsBusFailurePostsItsNoticeAndClosesTheLineToTheGlyph(t *testing.T) {
	t.Parallel()
	r, _ := statusShowingProfileRig(t)
	deleteTasksStream(t, r.url)
	r.adapter.inbox <- InboundMessage{Conversation: "discord:g1/t-session-no-bus", Kind: "group", AuthorID: "1001", MessageID: "nb-1", Text: "/session is prod safe to upgrade?"}
	waitFor(t, "the bus failure posted", postedContaining(r, noticeBusUnreachable))
	line := r.adapter.postsContaining("⏳ submitted…")
	if len(line) != 1 {
		t.Fatalf("posts = %q, want the session turn's line", r.adapter.postTexts())
	}
	id := line[0].MessageID
	waitFor(t, "the line closed to the glyph", func() bool {
		return slices.Contains(r.adapter.editsOf(id), terminalGlyph(lib.StateFailed))
	})
	if got := r.adapter.editsOf(id); !slices.Equal(got, []string{terminalGlyph(lib.StateFailed)}) {
		t.Fatalf("line edits = %q, want the glyph alone, the notice posted apart", got)
	}
}

// A session turn's failure the relay never delivered, found by the heal on
// the next message, closes the line to the glyph beside the status card the
// heal posts, not to a "failed" header above it.
func TestTheHealClosesASessionTurnsFailedLineToTheGlyph(t *testing.T) {
	t.Parallel()
	conv := "discord:g1/t-session-heal-failed"
	r, exec, id, taskID := sessionLineRigTask(t, conv)
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateFailed, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the relay closed the line", func() bool {
		return slices.Contains(r.adapter.editsOf(id), terminalGlyph(lib.StateFailed))
	})
	waitIdle(t, r, conv)
	// The record as a relay that missed the terminal leaves it.
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil {
		t.Fatal(err)
	}
	rec.ActiveTask = &ActiveTask{TaskID: taskID, StatusMsgID: id, SubmittedAt: time.Now().UTC()}
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	before := len(r.adapter.editsOf(id))
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "heal-1", Text: "and now?"}
	waitFor(t, "the heal's status card", postedContaining(r, "task `"+taskID+"` is **failed**"))
	waitFor(t, "the heal closed the line", func() bool { return len(r.adapter.editsOf(id)) > before })
	for _, e := range r.adapter.editsOf(id) {
		if strings.Contains(e, string(lib.StateFailed)) {
			t.Fatalf("line edits = %q, want it closed to %q", r.adapter.editsOf(id), terminalGlyph(lib.StateFailed))
		}
	}
}

// A session turn that never started, released by the heal on the next
// message, closes its line to the never-started mark beside the notice, as
// the reap's does, not to a "failed" header.
func TestTheHealClosesANeverStartedSessionTurnsLineToItsMark(t *testing.T) {
	t.Parallel()
	r, _ := statusShowingProfileRig(t)
	ctx := context.Background()
	conv := "discord:g1/t-session-heal-never"
	rec := seedTasklessDelegate(t, r, conv, defaultFirstEventGrace+time.Minute)
	rec.ActiveTask.StatusMsgID = "msg-session-heal-never"
	rec.Tasks[0].SessionLine = true
	if err := r.g.reg.Put(ctx, rec); err != nil {
		t.Fatal(err)
	}
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "heal-never-1", Text: "anyone there?"}
	waitFor(t, "the never-started notice", postedContaining(r, fmt.Sprintf(neverStartedNotice, "task-never", r.g.cfg.FirstEventGrace)))
	waitFor(t, "the line closed", func() bool { return len(r.adapter.editsOf("msg-session-heal-never")) > 0 })
	if got := r.adapter.editsOf("msg-session-heal-never"); !slices.Equal(got, []string{lineNotStartedMark}) {
		t.Fatalf("line edits = %q, want it closed to %q", got, lineNotStartedMark)
	}
}
