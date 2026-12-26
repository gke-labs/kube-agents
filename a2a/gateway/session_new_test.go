package gateway

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// finishSessionTurn runs one session turn to its end on rig r and returns
// the pod it ran on.
func finishSessionTurn(t *testing.T, r *rig, spawn *fakeSpawner, conv, id, text string) string {
	t.Helper()
	before := len(spawn.calls())
	sessionRigTurn(r, conv, id, text)
	waitFor(t, "spawn", func() bool { return len(spawn.calls()) == before+1 })
	call := spawn.calls()[before]
	origin := r.awaitTask(t, call.Session)
	exec := r.execFor(t, origin, call.Session)
	ctx := context.Background()
	if err := exec.PublishStatus(ctx, lib.StateSubmitted, false); err != nil {
		t.Fatal(err)
	}
	if err := exec.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitForRecord(t, r, conv, "turn ended", func(rec *SessionRecord) bool { return rec.ActiveTask == nil })
	return call.Session
}

// sendAs is one chat message from author into conv.
func sendAs(r *rig, conv, id, author, text string) {
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: author, MessageID: id, Text: text}
}

// freshPromptID is the message id of the /new prompt posted into conv.
func freshPromptID(t *testing.T, r *rig, conv string) string {
	t.Helper()
	var id string
	waitFor(t, "the /new prompt", func() bool {
		r.adapter.mu.Lock()
		defer r.adapter.mu.Unlock()
		for _, p := range r.adapter.posts {
			if p.Conversation == conv && strings.HasPrefix(p.Text, noticeFreshPrompt) {
				id = p.MessageID
				return true
			}
		}
		return false
	})
	return id
}

// editedTo reports whether message id in conv was edited to text.
func promptEditedTo(r *rig, conv, id, text string) func() bool {
	return func() bool {
		r.adapter.mu.Lock()
		defer r.adapter.mu.Unlock()
		for _, e := range r.adapter.edits {
			if e.Conversation == conv && e.MessageID == id && e.Text == text {
				return true
			}
		}
		return false
	}
}

// On the session route, "/new" asks first, and only the asker's yes acts:
// someone else's yes is refused and changes nothing; the asker's ends the
// conversation's session (its pod and its record go), the prompt is edited
// to say so, and the next message starts a conversation with no history (a
// new context, holding only that turn).
func TestNewAsksFirstAndOnlyTheAskersYesStartsFresh(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	conv := "discord:g1/thread-new1"
	ctx := context.Background()
	pod := finishSessionTurn(t, r, spawn, conv, "n-1", "I have 3 fig trees")
	old, _ := r.g.reg.Get(ctx, conv)
	if old == nil || !old.SessionRouted {
		t.Fatalf("record before /new: %+v", old)
	}

	sendAs(r, conv, "n-2", "1001", "/new")
	prompt := freshPromptID(t, r, conv)
	waitForRecord(t, r, conv, "the prompt on the record", func(rec *SessionRecord) bool { return rec.FreshPrompt != nil })
	if d := spawn.deleted(); len(d) != 0 {
		t.Fatalf("/new acted before its yes: deleted %v", d)
	}

	sendAs(r, conv, "n-3", "1002", "yes")
	waitFor(t, "someone else's yes refused", postedContaining(r, noticeFreshNotYours))
	if rec, _ := r.g.reg.Get(ctx, conv); rec == nil || rec.FreshPrompt == nil || len(spawn.deleted()) != 0 {
		t.Fatalf("someone else's yes changed something: %+v deleted=%v", rec, spawn.deleted())
	}

	sendAs(r, conv, "n-4", "1001", "yes")
	waitFor(t, "the prompt edited to the fresh start", promptEditedTo(r, conv, prompt, noticeFreshConversation))
	waitFor(t, "the pod retired", func() bool {
		for _, d := range spawn.deleted() {
			if d == pod {
				return true
			}
		}
		return false
	})
	waitFor(t, "the record retired", func() bool {
		rec, err := r.g.reg.Get(ctx, conv)
		return err == nil && rec == nil
	})

	before := len(spawn.calls())
	sendAs(r, conv, "n-5", "1001", "what fruit trees do I have?")
	waitFor(t, "a fresh spawn", func() bool { return len(spawn.calls()) == before+1 })
	fresh := waitForRecord(t, r, conv, "a fresh record", func(rec *SessionRecord) bool { return len(rec.Tasks) == 1 })
	if fresh.ContextID == old.ContextID {
		t.Fatalf("the conversation after /new kept its context %q", fresh.ContextID)
	}
	origin := r.awaitTask(t, spawn.calls()[before].Session)
	var m lib.Message
	if err := json.Unmarshal(origin.Payload, &m); err != nil {
		t.Fatal(err)
	}
	if got := joinTextParts(m.Parts); got != "what fruit trees do I have?" {
		t.Fatalf("the next turn's text = %q", got)
	}
}

// The asker's no keeps the conversation: the prompt is edited to say so,
// nothing goes, and a later "yes" is an ordinary turn again.
func TestNewNoKeepsTheConversation(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	conv := "discord:g1/thread-new4"
	ctx := context.Background()
	finishSessionTurn(t, r, spawn, conv, "k-1", "first")
	old, _ := r.g.reg.Get(ctx, conv)

	sendAs(r, conv, "k-2", "1001", "/new")
	prompt := freshPromptID(t, r, conv)
	sendAs(r, conv, "k-3", "1001", "no")
	waitFor(t, "the prompt edited to kept", promptEditedTo(r, conv, prompt, noticeFreshKept))
	rec := waitForRecord(t, r, conv, "the prompt cleared", func(rec *SessionRecord) bool { return rec.FreshPrompt == nil })
	if rec.ContextID != old.ContextID || len(spawn.deleted()) != 0 {
		t.Fatalf("no changed the conversation: %+v deleted=%v", rec, spawn.deleted())
	}
	before := len(spawn.calls())
	finishSessionTurn(t, r, spawn, conv, "k-4", "yes")
	if len(spawn.calls()) != before+1 {
		t.Fatal("a yes with no prompt open was not an ordinary turn")
	}
}

// A second "/new" while the prompt is open points at it rather than asking
// again.
func TestARepeatedNewWhileThePromptIsOpenPointsToIt(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	conv := "discord:g1/thread-new5"
	finishSessionTurn(t, r, spawn, conv, "p-1", "first")
	sendAs(r, conv, "p-2", "1001", "/new")
	freshPromptID(t, r, conv)
	sendAs(r, conv, "p-3", "1002", "/new")
	waitFor(t, "the pointer to the open prompt", postedContaining(r, noticeFreshAlreadyAsked))
	prompts := 0
	for _, p := range r.adapter.postTextsFor(conv) {
		if strings.HasPrefix(p, noticeFreshPrompt) {
			prompts++
		}
	}
	if prompts != 1 {
		t.Fatalf("%d /new prompts posted, want 1", prompts)
	}
}

// An unanswered prompt expires and says so on its own line, by the reaper's
// pass or by a late answer; either way nothing goes.
func TestAnUnansweredNewExpiresAndSaysSo(t *testing.T) {
	t.Parallel()
	for _, late := range []bool{false, true} {
		t.Run(map[bool]string{false: "reaper", true: "late yes"}[late], func(t *testing.T) {
			t.Parallel()
			r, spawn := startRigWithSpawnerRoute(t, RouteSession)
			conv := "discord:g1/thread-new6"
			ctx := context.Background()
			finishSessionTurn(t, r, spawn, conv, "e-1", "first")
			sendAs(r, conv, "e-2", "1001", "/new")
			prompt := freshPromptID(t, r, conv)
			rec := waitForRecord(t, r, conv, "the prompt on the record", func(rec *SessionRecord) bool { return rec.FreshPrompt != nil })
			rec.FreshPrompt.At = time.Now().Add(-freshPromptTTL - time.Minute)
			if err := r.g.reg.Put(ctx, rec); err != nil {
				t.Fatal(err)
			}
			if late {
				sendAs(r, conv, "e-3", "1001", "yes")
			} else {
				r.g.reapSession(ctx, rec)
			}
			waitFor(t, "the prompt edited to expired", promptEditedTo(r, conv, prompt, noticeFreshExpired))
			got := waitForRecord(t, r, conv, "the prompt cleared", func(rec *SessionRecord) bool { return rec.FreshPrompt == nil })
			if got.ContextID != rec.ContextID || len(spawn.deleted()) != 0 {
				t.Fatalf("an expired /new changed the conversation: %+v deleted=%v", got, spawn.deleted())
			}
		})
	}
}

// "/new" with a session task running is refused in one line that says what
// works, and changes nothing: the pod, the record and the task stay.
func TestNewRefusesWhileASessionTaskRuns(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	conv := "discord:g1/thread-new2"
	ctx := context.Background()
	sessionRigTurn(r, conv, "n-10", "a long task")
	waitFor(t, "spawn", func() bool { return len(spawn.calls()) == 1 })
	call := spawn.calls()[0]
	origin := r.awaitTask(t, call.Session)
	if err := r.execFor(t, origin, call.Session).PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	waitForRecord(t, r, conv, "the task running", func(rec *SessionRecord) bool { return rec.ActiveTask != nil })

	sessionRigTurn(r, conv, "n-11", "/new")
	waitFor(t, "the refusal", postedContaining(r, noticeFreshWhileRunning))
	if d := spawn.deleted(); len(d) != 0 {
		t.Fatalf("/new deleted %v while the task ran", d)
	}
	rec, _ := r.g.reg.Get(ctx, conv)
	if rec == nil || rec.ActiveTask == nil || rec.ActiveTask.TaskID != origin.TaskID {
		t.Fatalf("record changed by a refused /new: %+v", rec)
	}
}

// Off the session route, "/new" isn't the gateway's: it's the platform front
// door's own command, and reaches it as typed.
func TestNewOffTheSessionRouteReachesThePlatform(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "discord:g1/thread-new3"
	sessionRigTurn(r, conv, "n-20", "/new")
	task := r.awaitTask(t, "platform")
	var m lib.Message
	if err := json.Unmarshal(task.Payload, &m); err != nil {
		t.Fatal(err)
	}
	if got := joinTextParts(m.Parts); got != "/new" {
		t.Fatalf("the platform's turn = %q, want /new as typed", got)
	}
	for _, p := range r.adapter.postTexts() {
		if p == noticeFreshConversation {
			t.Fatal("the gateway answered /new off the session route")
		}
	}
}

// The "/new" prompt offers its two answers as buttons the gateway owns
// (chatmsg.Choice.Gateway on each, #8959): a press reaches the gateway as
// the presser's yes or no, and no adapter settles the message. Its text
// still names the typed answers, for a backend that draws no buttons.
func TestTheNewPromptOffersGatewayOwnedButtons(t *testing.T) {
	m := freshPromptMessage()
	if !strings.Contains(m.Text, freshYes) || !strings.Contains(m.Text, freshNo) {
		t.Fatalf("the prompt %q doesn't name its answers %q and %q", m.Text, freshYes, freshNo)
	}
	if m.Chat == nil || len(m.Chat.Choices) != 2 {
		t.Fatalf("the prompt's layout = %+v, want two choices", m.Chat)
	}
	if owned, err := chatmsg.GatewayOwned(m.Chat.Choices); err != nil || !owned {
		t.Fatalf("the prompt's choices are not all the gateway's: %+v (%v)", m.Chat.Choices, err)
	}
	replies := []string{m.Chat.Choices[0].Reply, m.Chat.Choices[1].Reply}
	if freshAnswer(replies[0]) != 1 || freshAnswer(replies[1]) != -1 {
		t.Fatalf("the choices reply %q, want a yes then a no", replies)
	}
}

// On a backend that draws buttons the prompt is laid out with them; on one
// that draws none it is posted as its text, as before.
func TestTheNewPromptIsPostedWithOrWithoutButtons(t *testing.T) {
	t.Parallel()
	for _, renders := range []bool{true, false} {
		r, spawn := startRigWithSpawnerRoute(t, RouteSession)
		r.adapter.mu.Lock()
		r.adapter.rendersChat = renders
		r.adapter.mu.Unlock()
		conv := fmt.Sprintf("discord:g1/thread-new-buttons-%v", renders)
		finishSessionTurn(t, r, spawn, conv, "b-1", "first")
		sendAs(r, conv, "b-2", "1001", "/new")
		freshPromptID(t, r, conv)
		r.adapter.mu.Lock()
		laid := len(r.adapter.chatPosts)
		r.adapter.mu.Unlock()
		if renders && laid != 1 {
			t.Fatalf("a drawing backend got %d laid-out posts, want the prompt's", laid)
		}
		if !renders && laid != 0 {
			t.Fatalf("a text backend got %d laid-out posts, want none", laid)
		}
	}
}

// End to end in the gateway (#9106): a press on the prompt by someone other
// than the asker is refused. The prompt stays open and unedited, and nothing
// edits it. The asker's press then settles it, and that edit is the only one.
// A press after it is settled is dropped: nobody typed it, so it is no turn.
func TestABystandersPressIsRefusedAndTheAskersSettlesThePrompt(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	r.adapter.mu.Lock()
	r.adapter.rendersChat = true
	r.adapter.mu.Unlock()
	conv := "discord:g1/thread-new-press"
	ctx := context.Background()
	finishSessionTurn(t, r, spawn, conv, "p-1", "first")
	sendAs(r, conv, "p-2", "1001", "/new")
	prompt := freshPromptID(t, r, conv)
	m := freshPromptMessage()
	press := func(id, author string, choice int) {
		r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: author, MessageID: id, Text: m.Chat.Choices[choice].Reply, Click: true, GatewayPressOn: prompt}
	}
	editsOfPrompt := func() int {
		r.adapter.mu.Lock()
		defer r.adapter.mu.Unlock()
		n := 0
		for _, e := range r.adapter.edits {
			if e.Conversation == conv && e.MessageID == prompt {
				n++
			}
		}
		return n
	}

	press("p-3", "1002", 0)
	waitFor(t, "the bystander refused", postedContaining(r, noticeFreshNotYours))
	if rec, _ := r.g.reg.Get(ctx, conv); rec == nil || rec.FreshPrompt == nil {
		t.Fatalf("the bystander's press closed the prompt: %+v", rec)
	}
	if n := editsOfPrompt(); n != 0 {
		t.Fatalf("the prompt was edited %d times after a bystander's press, want none", n)
	}

	press("p-4", "1001", 1)
	waitFor(t, "the prompt kept", promptEditedTo(r, conv, prompt, noticeFreshKept))
	if n := editsOfPrompt(); n != 1 {
		t.Fatalf("the prompt was edited %d times, want the asker's one", n)
	}

	// A stale press on the settled prompt is dropped: no task starts.
	before := len(spawn.calls())
	press("p-5", "1001", 0)
	waitFor(t, "the stale press dropped", loggedContaining(r, "dropping a press on a gateway prompt that is no longer open"))
	if rec, _ := r.g.reg.Get(ctx, conv); rec == nil || rec.ActiveTask != nil || len(spawn.calls()) != before {
		t.Fatalf("a stale press started something: %+v, spawns %d -> %d", rec, before, len(spawn.calls()))
	}
	if n := editsOfPrompt(); n != 1 {
		t.Fatalf("a stale press edited the settled prompt: %d edits", n)
	}
}

// A refused press on Google Chat, where a click names its presser, tells the
// presser alone by a private post rather than the thread (as a refused Stop
// press does); a typed refusal, or one on a backend without private posts,
// is the thread post as before.
func TestARefusedPressTellsThePresserAloneWhereItCan(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	conv := "gchat:spaces/S1/threads/T1"
	click := InboundMessage{Conversation: conv, Kind: sessionKindGroup, Click: true, Viewer: "users/2"}
	r.g.refuseFreshAnswer(conv, click, gchatBackend)
	if got := r.adapter.privatePosts(); len(got) != 1 || got[0].Text != noticeFreshNotYours || got[0].Viewer != "users/2" {
		t.Fatalf("private posts = %+v, want the refusal to users/2", got)
	}
	if hasPost(r.adapter, noticeFreshNotYours) {
		t.Fatal("a refused click on Google Chat was also posted to the thread")
	}
	typed := InboundMessage{Conversation: conv, Kind: sessionKindGroup, Viewer: ""}
	r.g.refuseFreshAnswer(conv, typed, gchatBackend)
	waitFor(t, "a typed refusal in the thread", postedContaining(r, noticeFreshNotYours))
}

// A message that starts a task while a "/new" prompt is open sets the
// prompt aside: its line says so, and a later yes or no goes to the task,
// not to the prompt.
func TestANewTaskSetsAsideAnOpenNewPrompt(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	conv := "discord:g1/thread-new7"
	finishSessionTurn(t, r, spawn, conv, "s-1", "first")
	sendAs(r, conv, "s-2", "1001", "/new")
	prompt := freshPromptID(t, r, conv)

	sendAs(r, conv, "s-3", "1001", "restart the checkout deployment")
	waitFor(t, "the prompt set aside", promptEditedTo(r, conv, prompt, noticeFreshSetAside))
	rec := waitForRecord(t, r, conv, "a task running and no prompt", func(rec *SessionRecord) bool {
		return rec.FreshPrompt == nil && rec.ActiveTask != nil
	})
	task := rec.ActiveTask.TaskID
	deletedBefore := len(spawn.deleted())

	sendAs(r, conv, "s-4", "1001", "yes")
	got := waitForRecord(t, r, conv, "the yes steered into the task", func(rec *SessionRecord) bool {
		return rec.ActiveTask != nil && rec.ActiveTask.TaskID == task
	})
	if got.ContextID != rec.ContextID || len(spawn.deleted()) != deletedBefore {
		t.Fatalf("the yes reached the set-aside prompt: %+v deleted=%v", got, spawn.deleted())
	}
}

// A yes after the task that set the prompt aside has ended is an ordinary
// turn too: the prompt is gone, not waiting.
func TestAYesAfterASetAsideTaskEndsIsAnOrdinaryTurn(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawnerRoute(t, RouteSession)
	conv := "discord:g1/thread-new8"
	ctx := context.Background()
	finishSessionTurn(t, r, spawn, conv, "y-1", "first")
	sendAs(r, conv, "y-2", "1001", "/new")
	freshPromptID(t, r, conv)
	finishSessionTurn(t, r, spawn, conv, "y-3", "restart the checkout deployment")
	rec, _ := r.g.reg.Get(ctx, conv)
	if rec == nil || rec.FreshPrompt != nil {
		t.Fatalf("after the task: %+v, want the prompt set aside", rec)
	}
	before := len(spawn.calls())
	finishSessionTurn(t, r, spawn, conv, "y-4", "yes")
	got, _ := r.g.reg.Get(ctx, conv)
	if len(spawn.calls()) != before+1 || got == nil || got.ContextID != rec.ContextID {
		t.Fatalf("the yes after the task reached the old prompt: %+v", got)
	}
}

// After "/session off", an open "/new" prompt answers nothing: a yes is an
// ordinary turn on the conversation's new route, and the record stays.
func TestAYesAfterSessionOffDoesNotStartFresh(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawner(t)
	conv := "discord:g1/thread-new9"
	ctx := context.Background()
	finishSessionTurn(t, r, spawn, conv, "o-1", "/session first task")
	sendAs(r, conv, "o-2", "1001", "/new")
	freshPromptID(t, r, conv)
	sendAs(r, conv, "o-3", "1001", "/session off")
	waitFor(t, "off ack", postedContaining(r, "session route off"))
	before, _ := r.g.reg.Get(ctx, conv)
	sendAs(r, conv, "o-4", "1001", "yes")
	task := r.awaitTask(t, "platform")
	var m lib.Message
	if err := json.Unmarshal(task.Payload, &m); err != nil {
		t.Fatal(err)
	}
	if got := joinTextParts(m.Parts); got != "yes" {
		t.Fatalf("the platform's turn = %q, want the yes as typed", got)
	}
	if after, _ := r.g.reg.Get(ctx, conv); after == nil || after.ContextID != before.ContextID {
		t.Fatalf("the yes after /session off retired the record: %+v", after)
	}
}

// On a platform-default install the session route is a per-conversation
// opt-in held on the record; a confirmed /new starts a fresh conversation on
// the route the person chose, not back on the platform.
func TestAYesAfterAnOptInKeepsTheSessionRoute(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawner(t)
	conv := "discord:g1/thread-new10"
	ctx := context.Background()
	finishSessionTurn(t, r, spawn, conv, "q-1", "/session first task")
	old, _ := r.g.reg.Get(ctx, conv)
	if old == nil || !old.SessionRouted || old.Addressee == RouteSession {
		t.Fatalf("record before /new is not an opt-in: %+v", old)
	}
	sendAs(r, conv, "q-2", "1001", "/new")
	prompt := freshPromptID(t, r, conv)
	sendAs(r, conv, "q-3", "1001", "yes")
	waitFor(t, "the prompt edited to the fresh start", promptEditedTo(r, conv, prompt, noticeFreshConversation))

	before := len(spawn.calls())
	sendAs(r, conv, "q-4", "1001", "what did I ask?")
	waitFor(t, "a fresh session spawn", func() bool { return len(spawn.calls()) == before+1 })
	fresh := waitForRecord(t, r, conv, "a fresh record", func(rec *SessionRecord) bool { return len(rec.Tasks) == 1 })
	if !fresh.SessionRouted || fresh.ContextID == old.ContextID {
		t.Fatalf("the conversation after /new: routed=%v context %q (was %q)", fresh.SessionRouted, fresh.ContextID, old.ContextID)
	}
}

// A press on the prompt that the answer case won't take is dropped, not run:
// after /session off the prompt is still on screen, and a press on it must
// not start a task reading "yes" on the default route, as a typed yes does.
func TestAPressAfterSessionOffIsDropped(t *testing.T) {
	t.Parallel()
	r, spawn := startRigWithSpawner(t)
	conv := "discord:g1/thread-new-press-off"
	finishSessionTurn(t, r, spawn, conv, "po-1", "/session first task")
	sendAs(r, conv, "po-2", "1001", "/new")
	prompt := freshPromptID(t, r, conv)
	sendAs(r, conv, "po-3", "1001", "/session off")
	waitFor(t, "off ack", postedContaining(r, "session route off"))
	// The prompt is set aside with the route, so its buttons don't stay
	// drawn over a question nobody can answer any more.
	waitFor(t, "the prompt set aside", promptEditedTo(r, conv, prompt, noticeFreshRouteOff))
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "group", AuthorID: "1001", MessageID: "po-4", Text: freshYes, Click: true, GatewayPressOn: prompt}
	waitFor(t, "the press dropped", loggedContaining(r, "dropping a press on a gateway prompt"))
	// The typed message after it is the sync point: the inbox is ordered,
	// and it is the platform's first turn here.
	sendAs(r, conv, "po-5", "1001", "what's next?")
	task := r.awaitTask(t, "platform")
	var m lib.Message
	if err := json.Unmarshal(task.Payload, &m); err != nil {
		t.Fatal(err)
	}
	if got := joinTextParts(m.Parts); got != "what's next?" {
		t.Fatalf("the platform's first turn = %q, want the typed message (the press must not have run)", got)
	}
}
