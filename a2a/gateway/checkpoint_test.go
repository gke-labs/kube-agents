package gateway

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// checkpointMarker is text only a checkpoint carries, so a view that shows
// it shows the checkpoint.
const checkpointMarker = "checkpoint-only-marker-7f3a"

// checkpointArtifact is the artifact a worker publishes, carrying marker.
func checkpointArtifact(t *testing.T, marker string) lib.Artifact {
	t.Helper()
	data, err := json.Marshal(lib.ContextCheckpointPart{Version: lib.ContextCheckpointVersion, Text: "summary: " + marker})
	if err != nil {
		t.Fatal(err)
	}
	return lib.Artifact{Name: lib.ArtifactContextCheckpoint, Parts: []lib.Part{{Kind: "data", Data: data}}}
}

// checkpointConversation is a record with four turns and a checkpoint
// written by the third, as the rehydration tests use it.
func checkpointConversation(key string) (*SessionRecord, *ContextCheckpoint) {
	alice := TaskRequester{Backend: "slack", Subject: "alice-hash"}
	bob := TaskRequester{Backend: "slack", Subject: "bob-hash"}
	rec := &SessionRecord{Key: key, ContextID: "ctx-" + key, Tasks: []TaskRef{
		{ID: "task-cp-1", Addressee: "platform", Request: "opening turn: heron-7", Requester: &alice},
		{ID: "task-cp-2", Addressee: "platform", Request: "second turn", Requester: &alice},
		{ID: "task-cp-3", Addressee: "platform", Request: "third turn", Requester: &bob},
		{ID: "task-cp-4", Addressee: "platform", Request: "fourth turn", Requester: &bob},
	}}
	since := time.Now().Add(-time.Hour).UTC()
	cp := &ContextCheckpoint{
		SessionKey: key, ContextID: rec.ContextID, Text: "the user's staging cluster is heron-7",
		Through: "task-cp-3", WrittenAt: time.Now().UTC(),
		Authors: []TaskRequester{alice}, AuthorsSince: since,
	}
	return rec, cp
}

// A conversation with a checkpoint rehydrates from it: the summary, then the
// turns from the one that wrote it on, verbatim. The turns it covers are not
// replayed, and the people the pod is checked against are the checkpoint's
// authors plus the replayed turns'.
func TestTheRehydrationPrimerReplaysTheCheckpointAndTheTurnsAfterIt(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	rec, cp := checkpointConversation("discord:g1/cp-replay")
	if err := r.g.reg.PutCheckpoint(ctx, cp); err != nil {
		t.Fatal(err)
	}
	primer, authors, unknown, since := r.g.buildRehydrationPrimer(ctx, rec, "")
	if !strings.Contains(primer, cp.Text) || !strings.Contains(primer, primerCheckpointLabel) {
		t.Fatalf("the primer doesn't carry the checkpoint:\n%s", primer)
	}
	if strings.Contains(primer, "opening turn") || strings.Contains(primer, "second turn") {
		t.Errorf("a turn the checkpoint covers was replayed:\n%s", primer)
	}
	if !strings.Contains(primer, "third turn") || !strings.Contains(primer, "fourth turn") {
		t.Errorf("the turns from the checkpoint's own on weren't replayed:\n%s", primer)
	}
	if strings.Index(primer, cp.Text) > strings.Index(primer, "third turn") {
		t.Error("the summary doesn't come before the turns after it")
	}
	if !containsRequester(authors, cp.Authors[0]) || !containsRequester(authors, *rec.Tasks[2].Requester) {
		t.Errorf("authors = %v, want the checkpoint's and the replayed turns'", authors)
	}
	if unknown {
		t.Error("a complete author set came back marked unknown")
	}
	// The checkpoint's people carry no age into the live set: their copy
	// there is new. The fixture's turns have no start, so nothing does.
	if !since.IsZero() {
		t.Errorf("since = %v, want none: the checkpoint's authors don't age the live set", since)
	}
}

// Every way a checkpoint may not stand in for its turns sends the primer down
// the transcript path, unchanged: the opening turn is back.
func TestACheckpointThatDoesNotApplyLeavesTheTranscriptPrimer(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	cases := map[string]func(*ContextCheckpoint){
		"another conversation under the key": func(cp *ContextCheckpoint) { cp.ContextID = "ctx-older" },
		"its task no longer in the history":  func(cp *ContextCheckpoint) { cp.Through = "task-trimmed" },
		"no author set":                      func(cp *ContextCheckpoint) { cp.Authors = nil },
		"an author set marked unknown":       func(cp *ContextCheckpoint) { cp.AuthorsUnknown = true },
		"no task named":                      func(cp *ContextCheckpoint) { cp.Through = "" },
		"text over the cap":                  func(cp *ContextCheckpoint) { cp.Text = strings.Repeat("x", lib.ContextCheckpointTextCap+1) },
		"empty text":                         func(cp *ContextCheckpoint) { cp.Text = " " },
	}
	n := 0
	for name, spoil := range cases {
		n++
		rec, cp := checkpointConversation("discord:g1/cp-not-" + string(rune('a'+n)))
		spoil(cp)
		if err := r.g.reg.PutCheckpoint(ctx, cp); err != nil {
			t.Fatal(err)
		}
		primer, _, _, _ := r.g.buildRehydrationPrimer(ctx, rec, "")
		if strings.Contains(primer, primerCheckpointLabel) || !strings.Contains(primer, "opening turn") {
			t.Errorf("%s: want the transcript primer, got (%d bytes):\n%q", name, len(primer), primer)
		}
	}
}

// The ids tied to a checkpoint live as long as its text, past AskTTL: a
// conversation resumed on day 3 from a checkpoint whose author spoke on day
// 1 starts its pod with that author in the live set, so a delegation from
// the pod is checked against them. The live copy is new, so the ask bound
// doesn't clear it on the next scan.
func TestADay3ResumeIsCheckedAgainstADay1Author(t *testing.T) {
	t.Parallel()
	r, _ := startRigWithSpawner(t)
	ctx := context.Background()
	rec, cp := checkpointConversation("discord:g1/cp-day3")
	rec.BusSession, rec.Addressee = "chat-otter-day3", "chat-otter-day3"
	day1 := time.Now().Add(-48 * time.Hour).UTC()
	cp.AuthorsSince, cp.WrittenAt = day1, day1
	for i := range rec.Tasks {
		rec.Tasks[i].Requester, rec.Tasks[i].Request = nil, "" // cleared by the ask bound
	}
	rec.Tasks = append(rec.Tasks, TaskRef{ID: "task-day3", Addressee: rec.BusSession, Request: "and now?"})
	cp.Through = "task-cp-4"
	if err := r.g.reg.PutCheckpoint(ctx, cp); err != nil {
		t.Fatal(err)
	}
	r.g.ensureSessionPod(ctx, rec, "task-day3", 0)
	authors, unknown, _ := rec.sessionAuthorsOf()
	if !containsRequester(authors, cp.Authors[0]) {
		t.Fatalf("live author set on day 3 = %v, want the day-1 author from the checkpoint", authors)
	}
	if unknown {
		t.Error("the live set came back marked unknown")
	}
	if r.g.sessionAuthorsExpired(rec, time.Now()) {
		t.Error("the ask bound would clear the day-1 author on the next scan; the live copy should be new")
	}
}

// A checkpoint with nothing after it is a primer on its own.
func TestACheckpointWithNoLaterTurnsIsThePrimer(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	rec, cp := checkpointConversation("discord:g1/cp-alone")
	cp.Through = "task-cp-4"
	if err := r.g.reg.PutCheckpoint(ctx, cp); err != nil {
		t.Fatal(err)
	}
	primer, _, _, _ := r.g.buildRehydrationPrimer(ctx, rec, "task-cp-4")
	if !strings.Contains(primer, cp.Text) {
		t.Fatalf("no primer from a checkpoint with no turns after it:\n%s", primer)
	}
	if strings.Contains(primer, "fourth turn") {
		t.Error("the turn being started was replayed as history")
	}
}

// The turns after a checkpoint fill the room beside it newest first; past
// the cap, the oldest go and the primer says where.
func TestTheTurnsAfterACheckpointKeepTheNewestWithinTheCap(t *testing.T) {
	summary := strings.Repeat("s", lib.ContextCheckpointTextCap)
	var turns []string
	for i := 0; i < 8; i++ {
		turns = append(turns, "\n"+primerFenced("The user said", strings.Repeat("x", 1000)+" turn-"+string(rune('a'+i))))
	}
	got, kept := primerFromCheckpoint(summary, turns)
	if len(got) > primerCap {
		t.Fatalf("primer is %d bytes, over the %d cap", len(got), primerCap)
	}
	if !strings.Contains(got, summary) || !strings.Contains(got, "turn-h") || strings.Contains(got, "turn-a") {
		t.Errorf("want the summary and the newest turns, the oldest dropped:\n%.300s", got)
	}
	if !strings.Contains(got, primerOmitted) || strings.Index(got, primerOmitted) > strings.Index(got, "turn-h") {
		t.Error("the primer doesn't mark the dropped turns before the kept ones")
	}
	if kept[len(kept)-1] != len(turns)-1 {
		t.Errorf("kept = %v, want the newest last", kept)
	}
	small, smallKept := primerFromCheckpoint("short", turns[:2])
	if strings.Contains(small, primerOmitted) || len(smallKept) != 2 {
		t.Error("turns that fit beside the summary were dropped or marked")
	}
}

// A turn after the checkpoint dropped to fit is text the pod never reads,
// so its person isn't counted; the kept turns' people and the checkpoint's
// are.
func TestThePrimerCountsOnlyTheTurnsItKeepsBesideACheckpoint(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	rec, cp := checkpointConversation("discord:g1/cp-kept-people")
	cp.Text = strings.Repeat("s", lib.ContextCheckpointTextCap)
	for i := 0; i < 8; i++ {
		who := TaskRequester{Backend: "slack", Subject: "tail-" + string(rune('a'+i))}
		rec.Tasks = append(rec.Tasks, TaskRef{ID: "task-tail-" + string(rune('a'+i)), Addressee: "platform", Request: strings.Repeat("x", 1000), Requester: &who})
	}
	if err := r.g.reg.PutCheckpoint(ctx, cp); err != nil {
		t.Fatal(err)
	}
	primer, authors, _, _ := r.g.buildRehydrationPrimer(ctx, rec, "")
	if !strings.Contains(primer, primerOmitted) {
		t.Fatal("fixture assumption broken: every turn after the checkpoint fit")
	}
	has := func(subject string) bool {
		for _, a := range authors {
			if a.Subject == subject {
				return true
			}
		}
		return false
	}
	if has("tail-a") {
		t.Error("a turn dropped from beside the checkpoint was counted")
	}
	if !has("tail-h") || !has(cp.Authors[0].Subject) {
		t.Errorf("authors = %v, want the newest kept turn's and the checkpoint's", authors)
	}
}

// The checkpoint's cap leaves room beside it: at most half the primer.
func TestTheCheckpointCapLeavesRoomForTurns(t *testing.T) {
	if lib.ContextCheckpointTextCap > primerCap/2 {
		t.Errorf("lib.ContextCheckpointTextCap = %d, over half of primerCap %d", lib.ContextCheckpointTextCap, primerCap)
	}
}

// The sweep visits a bounded batch and resumes from its cursor, so a bucket
// with more checkpoints than one batch is covered over several passes.
func TestCheckpointListingResumesFromItsCursor(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	for i := 0; i < 5; i++ {
		_, cp := checkpointConversation("discord:g1/cp-page-" + string(rune('a'+i)))
		if err := r.g.reg.PutCheckpoint(ctx, cp); err != nil {
			t.Fatal(err)
		}
	}
	seen := map[string]bool{}
	cursor, passes := "", 0
	for {
		passes++
		last, done, err := r.g.reg.checkpointEntries(ctx, cursor, 2, func(key string, _ uint64, _ *ContextCheckpoint) error {
			if seen[key] {
				t.Errorf("%s visited twice", key)
			}
			seen[key] = true
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
		if done {
			break
		}
		if passes > 5 {
			t.Fatal("the listing never finished")
		}
		cursor = last
	}
	if len(seen) != 5 || passes != 3 {
		t.Errorf("visited %d checkpoints in %d passes, want 5 in 3", len(seen), passes)
	}
}

// The reap scan that deletes a record past SessionTTL deletes its checkpoint
// with it.
func TestAnExpiredRecordTakesItsCheckpointWithIt(t *testing.T) {
	t.Parallel()
	r := startRigWith(t, func(c *Config) { c.SessionTTL = time.Hour })
	ctx := context.Background()
	rec, cp := checkpointConversation("discord:g1/cp-expire")
	rec.LastActivity = time.Now().Add(-2 * time.Hour)
	if err := r.g.reg.Create(ctx, rec); err != nil {
		t.Fatal(err)
	}
	if err := r.g.reg.PutCheckpoint(ctx, cp); err != nil {
		t.Fatal(err)
	}
	r.g.reapSession(ctx, rec)
	if got, _ := r.g.reg.Get(ctx, rec.Key); got != nil {
		t.Fatal("fixture assumption broken: the record wasn't due for deletion")
	}
	if got, err := r.g.reg.GetCheckpoint(ctx, rec.Key); err != nil || got != nil {
		t.Errorf("checkpoint after its record was deleted = %+v, %v; want none", got, err)
	}
}

// The sweep deletes checkpoints with no conversation (a failed delete, a
// rollback to a gateway that didn't delete them) and ones under a key a new
// conversation now uses, and keeps the rest.
func TestTheSweepDeletesCheckpointsWithNoConversation(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	live, liveCP := checkpointConversation("discord:g1/cp-live")
	reused, reusedCP := checkpointConversation("discord:g1/cp-reused")
	_, orphanCP := checkpointConversation("discord:g1/cp-orphan")
	reusedCP.ContextID = "ctx-the-conversation-before"
	for _, rec := range []*SessionRecord{live, reused} {
		if err := r.g.reg.Create(ctx, rec); err != nil {
			t.Fatal(err)
		}
	}
	for _, cp := range []*ContextCheckpoint{liveCP, reusedCP, orphanCP} {
		if err := r.g.reg.PutCheckpoint(ctx, cp); err != nil {
			t.Fatal(err)
		}
	}
	r.g.sweepCheckpoints(ctx)
	if got, _ := r.g.reg.GetCheckpoint(ctx, live.Key); got == nil {
		t.Error("the sweep deleted a live conversation's checkpoint")
	}
	for _, key := range []string{reused.Key, orphanCP.SessionKey} {
		if got, _ := r.g.reg.GetCheckpoint(ctx, key); got != nil {
			t.Errorf("checkpoint for %s survived the sweep", key)
		}
	}
}

// forget_all's reach: every checkpoint whose author set lists the person
// goes, as does one whose set doesn't list everyone; others stay.
func TestForgetAllDeletesEveryCheckpointThatMayCarryThePerson(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	alice := TaskRequester{Backend: "slack", Subject: "alice-hash"}
	carol := TaskRequester{Backend: "slack", Subject: "carol-hash"}
	_, solo := checkpointConversation("discord:g1/cp-forget-solo")
	_, shared := checkpointConversation("discord:g1/cp-forget-shared")
	shared.Authors = []TaskRequester{carol, alice}
	_, overflowed := checkpointConversation("discord:g1/cp-forget-overflow")
	overflowed.Authors, overflowed.AuthorsUnknown = []TaskRequester{carol}, true
	_, others := checkpointConversation("discord:g1/cp-forget-others")
	others.Authors = []TaskRequester{carol}
	for _, cp := range []*ContextCheckpoint{solo, shared, overflowed, others} {
		if err := r.g.reg.PutCheckpoint(ctx, cp); err != nil {
			t.Fatal(err)
		}
	}
	n, err := r.g.reg.DeleteCheckpointsBy(ctx, alice)
	if err != nil || n != 3 {
		t.Fatalf("DeleteCheckpointsBy = %d, %v; want 3", n, err)
	}
	for _, cp := range []*ContextCheckpoint{solo, shared, overflowed} {
		if got, _ := r.g.reg.GetCheckpoint(ctx, cp.SessionKey); got != nil {
			t.Errorf("checkpoint for %s survived forget_all", cp.SessionKey)
		}
	}
	if got, _ := r.g.reg.GetCheckpoint(ctx, others.SessionKey); got == nil {
		t.Error("forget_all deleted a checkpoint the person isn't in")
	}
}

// The checkpoint never reaches the room: a turn that publishes one posts its
// answer and nothing of the summary.
func TestACheckpointNeverReachesTheRoom(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/cp-room"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "d-cp-room", Text: "audit the fleet"}
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishArtifact(ctx, checkpointArtifact(t, checkpointMarker)); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "the fleet is fine"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the answer in the room", func() bool {
		return strings.Contains(strings.Join(r.adapter.postTexts(), "\n")+strings.Join(r.adapter.editTexts(), "\n"), "the fleet is fine")
	})
	waitForRecord(t, r, conv, "the terminal handled", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })
	seen := strings.Join(append(r.adapter.postTexts(), r.adapter.editTexts()...), "\n")
	for _, term := range r.adapter.terminalPosts() {
		seen += "\n" + term.Text
	}
	if strings.Contains(seen, checkpointMarker) {
		t.Errorf("the checkpoint reached the room:\n%s", seen)
	}
}

// The checkpoint never reaches an A2A door caller: tasks/get on a turn that
// published one carries the answer as its only artifact, and no history
// entry or status line carries the summary.
func TestACheckpointNeverReachesAnA2ADoorCaller(t *testing.T) {
	t.Parallel()
	r := startA2ARig(t)
	task := taskOf(t, r.rpc(t, a2aTestCaller, a2aMethodSend, sendParams("audit the fleet", "m-cp", "", false)))
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	if err := exec.PublishArtifact(context.Background(), checkpointArtifact(t, checkpointMarker)); err != nil {
		t.Fatal(err)
	}
	r.complete(t, origin, "the fleet is fine")
	done := r.getUntil(t, a2aTestCaller, task.ID, "the task to complete", func(task a2aTaskObject) bool {
		return task.Status.State == lib.StateCompleted
	})
	if len(done.Artifacts) != 1 || done.Artifacts[0].Name != lib.ArtifactResult {
		t.Errorf("artifacts = %+v, want the result alone", done.Artifacts)
	}
	raw, err := json.Marshal(done)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), checkpointMarker) {
		t.Errorf("tasks/get carries the checkpoint: %s", raw)
	}
}

// The checkpoint never reaches the inject door's conversation: no entry of
// any kind carries the summary.
func TestACheckpointNeverReachesTheInjectDoor(t *testing.T) {
	t.Parallel()
	r := startInjectRig(t)
	reply := r.inject(t, "case-cp", injectTestAuthor, "audit the fleet")
	origin := r.awaitTask(t, "platform")
	exec := r.execFor(t, origin, "platform")
	ctx := context.Background()
	if err := exec.PublishArtifact(ctx, checkpointArtifact(t, checkpointMarker)); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishArtifact(ctx, lib.Artifact{Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "the fleet is fine"}}}); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	var entries []InjectEntry
	terminal, after := "", 0
	deadline := time.Now().Add(30 * time.Second)
	for time.Now().Before(deadline) && terminal == "" {
		page := r.conversation(t, reply.Conversation, after, reply.TaskID, injectTestWait)
		entries = append(entries, page.Entries...)
		after, terminal = page.LastSeq, page.Terminal
	}
	if terminal != string(lib.StateCompleted) {
		t.Fatalf("terminal = %q, want completed", terminal)
	}
	raw, err := json.Marshal(entries)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), "the fleet is fine") {
		t.Fatalf("fixture assumption broken: the answer isn't in the conversation: %s", raw)
	}
	if strings.Contains(string(raw), checkpointMarker) {
		t.Errorf("the inject conversation carries the checkpoint: %s", raw)
	}
}
