package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

type notifyPost struct{ space, thread, text string }

type fakeNotifyPoster struct {
	mu      sync.Mutex
	posts   []notifyPost
	failAt  int // 1-based post index to fail; 0 never
	landsIn string
	noName  bool              // answer with an empty message name
	before  func(text string) // runs before each post lands, outside the lock
}

func (f *fakeNotifyPoster) PostNotify(space, thread, text string) (string, string, error) {
	if f.before != nil {
		f.before(text)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.posts = append(f.posts, notifyPost{space, thread, text})
	n := len(f.posts)
	if n == f.failAt {
		return "", "", errors.New("relay answered 403")
	}
	landed := thread
	if landed == "" {
		landed = f.landsIn
	}
	if f.noName {
		return "", landed, nil
	}
	return space + "/messages/m" + string(rune('0'+n)), landed, nil
}

func (f *fakeNotifyPoster) all() []notifyPost {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]notifyPost(nil), f.posts...)
}

const testHome = "spaces/HOME"

func newTestNotifier(t *testing.T, p *fakeNotifyPoster) *Notifier {
	t.Helper()
	n, err := NewGchatNotifier(p, testHome, nil)
	if err != nil {
		t.Fatalf("NewGchatNotifier: %v", err)
	}
	return n
}

func serveJSON(t *testing.T, n *Notifier, req lib.NotifyRequest) lib.NotifyReply {
	t.Helper()
	body, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	return serveBytes(t, n, body)
}

// serveBytes runs one request the way the worker does, synchronously, and
// returns the one answer it gives.
func serveBytes(t *testing.T, n *Notifier, body []byte) lib.NotifyReply {
	t.Helper()
	req, home, refusal := n.validate(body)
	if refusal != nil {
		if refusal.Kept {
			// As handle does: the keeper answers once the store has the post.
			done := make(chan lib.NotifyReply, 1)
			n.keepRefused(req, func(r lib.NotifyReply) { done <- r })
			return <-done
		}
		return *refusal
	}
	var answers []lib.NotifyReply
	n.post(notifyJob{req: req, home: home, answer: func(r lib.NotifyReply) { answers = append(answers, r) }})
	if len(answers) != 1 {
		t.Fatalf("post answered %d times, want exactly once: %+v", len(answers), answers)
	}
	return answers[0]
}

func TestNotifyRefusesAHomeThatIsNotASpace(t *testing.T) {
	for _, home := range []string{"spaces/", "spaces/A/threads/B", "AAAA", "users/123"} {
		if _, err := NewGchatNotifier(&fakeNotifyPoster{}, home, nil); err == nil {
			t.Errorf("home %q accepted; want refused at start", home)
		}
	}
}

func TestNotifyStartsANewThreadInTheHomeSpace(t *testing.T) {
	p := &fakeNotifyPoster{landsIn: testHome + "/threads/T1"}
	got := serveJSON(t, newTestNotifier(t, p), lib.NotifyRequest{Text: "drift found"})
	if got.Error != "" {
		t.Fatalf("refused: %s", got.Error)
	}
	posts := p.all()
	if len(posts) != 1 || posts[0] != (notifyPost{testHome, "", "drift found"}) {
		t.Fatalf("posts = %+v, want one new-thread post into the home space", posts)
	}
	if got.ThreadID != testHome+"/threads/T1" || got.MessageID == "" {
		t.Errorf("reply = %+v, want the landed thread and the message", got)
	}
}

func TestNotifyRepliesOnAHomeThread(t *testing.T) {
	p := &fakeNotifyPoster{}
	thread := testHome + "/threads/T9"
	got := serveJSON(t, newTestNotifier(t, p), lib.NotifyRequest{Text: "follow-up", Thread: thread})
	if got.Error != "" || got.ThreadID != thread {
		t.Fatalf("reply = %+v, want it on %s", got, thread)
	}
	if posts := p.all(); len(posts) != 1 || posts[0].thread != thread || posts[0].space != testHome {
		t.Errorf("posts = %+v", posts)
	}
}

// The home channel is the whole of where a notify may land. A thread in any
// other space, or anything shaped otherwise, is refused before a post.
func TestNotifyRefusesAThreadOutsideTheHomeSpace(t *testing.T) {
	for _, thread := range []string{
		"spaces/OTHER/threads/T1",
		"spaces/HOMEX/threads/T1", // prefix of the home name, not the home
		testHome,
		testHome + "/threads/",
		testHome + "/threads/T1/extra",
		testHome + "/messages/M1",
		"users/123",
	} {
		p := &fakeNotifyPoster{}
		got := serveJSON(t, newTestNotifier(t, p), lib.NotifyRequest{Text: "x", Thread: thread})
		if got.Error == "" {
			t.Errorf("thread %q accepted; want refused", thread)
		}
		if posts := p.all(); len(posts) != 0 {
			t.Errorf("thread %q: posted %+v before refusing", thread, posts)
		}
	}
}

func TestNotifyRefusesMalformedRequests(t *testing.T) {
	n := newTestNotifier(t, &fakeNotifyPoster{})
	for name, body := range map[string][]byte{
		"not json":   []byte("hello"),
		"empty text": []byte(`{"text":"   "}`),
		"too large":  []byte(`{"text":"` + strings.Repeat("a", notifyMaxBody) + `"}`),
	} {
		if got := serveBytes(t, n, body); got.Error == "" {
			t.Errorf("%s: accepted", name)
		}
	}
}

// A long report goes out in chunks, the first starting the thread and the
// rest replying on it, and the reply names the first message.
func TestNotifyChunksALongReportIntoOneThread(t *testing.T) {
	p := &fakeNotifyPoster{landsIn: testHome + "/threads/T1"}
	text := strings.Repeat("line of a long audit report\n", 200)
	got := serveJSON(t, newTestNotifier(t, p), lib.NotifyRequest{Text: text})
	posts := p.all()
	if len(posts) < 2 {
		t.Fatalf("posted %d chunks; want the report split", len(posts))
	}
	if posts[0].thread != "" {
		t.Errorf("first chunk thread = %q, want a new thread", posts[0].thread)
	}
	for i, post := range posts[1:] {
		if post.thread != testHome+"/threads/T1" {
			t.Errorf("chunk %d thread = %q, want the first chunk's thread", i+2, post.thread)
		}
	}
	if got.MessageID != testHome+"/messages/m1" || got.ThreadID != testHome+"/threads/T1" {
		t.Errorf("reply = %+v", got)
	}
}

// A failure after the first chunk does not change the answer: the caller
// already has where the text started, and is answered once.
func TestNotifyAnswersOnceWhenALaterChunkFails(t *testing.T) {
	p := &fakeNotifyPoster{landsIn: testHome + "/threads/T1", failAt: 2}
	got := serveJSON(t, newTestNotifier(t, p), lib.NotifyRequest{Text: strings.Repeat("x\n", 2000)})
	if got.Error != "" || got.MessageID == "" || got.ThreadID != testHome+"/threads/T1" {
		t.Errorf("reply = %+v, want the first chunk's message and thread", got)
	}
	if n := len(p.all()); n != 2 {
		t.Errorf("posted %d chunks, want 2 (the second failed and the rest were not tried)", n)
	}
}

func TestNotifyReportsAFirstPostFailure(t *testing.T) {
	p := &fakeNotifyPoster{failAt: 1}
	got := serveJSON(t, newTestNotifier(t, p), lib.NotifyRequest{Text: "x"})
	if got.Error == "" || got.MessageID != "" {
		t.Errorf("reply = %+v, want the failure and no message", got)
	}
}

// Over the bus: a request whose reply subject is in the notify reply
// namespace is answered there, and one whose reply subject is anywhere else
// is dropped unanswered - the gateway does not reply on a subject the
// requester chose freely.
func TestNotifyAnswersOnlyInTheReplyNamespace(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	client, err := lib.Connect(ctx, s.ClientURL(), lib.WithName("notify-gateway"))
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer client.Close()
	p := &fakeNotifyPoster{landsIn: testHome + "/threads/T1"}
	sub, err := newTestNotifier(t, p).Start(client)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	defer sub.Stop()

	agent, err := connectTest(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer agent.Close()
	body, _ := json.Marshal(lib.NotifyRequest{Text: "alert"})

	ask := func(reply string) (*nats.Msg, error) {
		in, err := agent.SubscribeSync(reply)
		if err != nil {
			t.Fatal(err)
		}
		defer in.Unsubscribe()
		if err := agent.PublishRequest(lib.NotifySubjectGchat, reply, body); err != nil {
			t.Fatal(err)
		}
		return in.NextMsg(2 * time.Second)
	}

	msg, err := ask(lib.NotifyReplyPrefix + "r1")
	if err != nil {
		t.Fatalf("no answer in the reply namespace: %v", err)
	}
	var got lib.NotifyReply
	if err := json.Unmarshal(msg.Data, &got); err != nil || got.ThreadID != testHome+"/threads/T1" {
		t.Fatalf("answer = %s (%v)", msg.Data, err)
	}

	for _, reply := range []string{"_INBOX.agent.r2", "chat.notify.reply.other.r3", lib.NotifyReplyPrefix[:len(lib.NotifyReplyPrefix)-1]} {
		if msg, err := ask(reply); err == nil {
			t.Errorf("answered on %q (%s); want dropped", reply, msg.Data)
		}
	}
	if n := len(p.all()); n != 1 {
		t.Errorf("posted %d times; the dropped requests must not post", n)
	}
}

type blockingPoster struct{ release chan struct{} }

func (b *blockingPoster) PostNotify(space, thread, text string) (string, string, error) {
	<-b.release
	return space + "/messages/1", space + "/threads/1", nil
}

// A full queue is refused at once, over the bus, rather than left to time
// out: a sender in a loop gets an answer, and the requests already accepted
// still post.
func TestNotifyRefusesWhenTheQueueIsFull(t *testing.T) {
	s := startServer(t)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	client, err := lib.Connect(ctx, s.ClientURL(), lib.WithName("notify-gateway"))
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	poster := &blockingPoster{release: make(chan struct{})}
	n, err := NewGchatNotifier(poster, testHome, nil)
	if err != nil {
		t.Fatal(err)
	}
	sub, err := n.Start(client)
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Stop()
	defer close(poster.release)

	agent, err := connectTest(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer agent.Close()
	in, err := agent.SubscribeSync(lib.NotifyReplyPrefix + ">")
	if err != nil {
		t.Fatal(err)
	}
	body, _ := json.Marshal(lib.NotifyRequest{Text: "x"})
	// One in the worker's hands, notifyQueueDepth queued, one more refused.
	for i := 0; i < notifyQueueDepth+2; i++ {
		if err := agent.PublishRequest(lib.NotifySubjectGchat, lib.NotifyReplyPrefix+"q", body); err != nil {
			t.Fatal(err)
		}
	}
	msg, err := in.NextMsg(5 * time.Second)
	if err != nil {
		t.Fatalf("no refusal while the queue was full: %v", err)
	}
	var got lib.NotifyReply
	if err := json.Unmarshal(msg.Data, &got); err != nil || !strings.Contains(got.Error, "already waiting") {
		t.Errorf("first answer = %s, want the queue-full refusal", msg.Data)
	}
}

// Stop answers every accepted request before the connection closes: the post
// in flight finishes and succeeds, and what is still queued is refused, never
// left silent (silence reads as "may have posted" and is not retried). A
// request arriving after Stop is refused, not sent on the closed queue.
func TestStopAnswersEveryAcceptedRequest(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	client, err := lib.Connect(ctx, s.ClientURL(), lib.WithName("notify-gateway"))
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	poster := &blockingPoster{release: make(chan struct{})}
	n, err := NewGchatNotifier(poster, testHome, nil)
	if err != nil {
		t.Fatal(err)
	}
	sub, err := n.Start(client)
	if err != nil {
		t.Fatal(err)
	}

	agent, err := connectTest(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer agent.Close()
	in, err := agent.SubscribeSync(lib.NotifyReplyPrefix + ">")
	if err != nil {
		t.Fatal(err)
	}
	body, _ := json.Marshal(lib.NotifyRequest{Text: "x"})
	for i := 0; i < 3; i++ {
		if err := agent.PublishRequest(lib.NotifySubjectGchat, lib.NotifyReplyPrefix+"s", body); err != nil {
			t.Fatal(err)
		}
	}
	_ = agent.Flush()
	time.Sleep(300 * time.Millisecond) // the worker holds the first; two are queued

	stopped := make(chan struct{})
	go func() { sub.Stop(); close(stopped) }()

	// The two queued requests are refused while the post in flight is still
	// blocked: their answer does not wait on it.
	for i := 0; i < 2; i++ {
		msg, err := in.NextMsg(2 * time.Second)
		if err != nil {
			t.Fatalf("queued request %d not answered while the in-flight post was blocked: %v", i+1, err)
		}
		var got lib.NotifyReply
		_ = json.Unmarshal(msg.Data, &got)
		if got.Error != notifyStoppingRefusal || !got.Retry {
			t.Errorf("queued answer %d = %+v, want the stopping refusal, marked retry", i+1, got)
		}
	}
	close(poster.release)
	msg, err := in.NextMsg(2 * time.Second)
	if err != nil {
		t.Fatalf("the in-flight post was not answered: %v", err)
	}
	var got lib.NotifyReply
	_ = json.Unmarshal(msg.Data, &got)
	if got.MessageID == "" {
		t.Errorf("in-flight answer = %+v, want the post", got)
	}
	select {
	case <-stopped:
	case <-time.After(notifyStopGrace):
		t.Fatal("Stop did not return")
	}

	// After Stop: refused under the lock, no panic on the closed queue.
	n.handle(&nats.Msg{Subject: lib.NotifySubjectGchat, Reply: lib.NotifyReplyPrefix + "late", Data: body})
}

// routeArmWait bounds how long TestRunServesUntilItsContextEnds probes for
// the route Run binds, in 250 ms requests; routeStopWait is how long Run
// then has to return once its context ends. The test's context outlives
// both, since Run stops serving the moment it ends and a probe after that
// can only fail.
const (
	routeArmWait  = 30 * time.Second
	routeStopWait = 5 * time.Second
)

// Run binds and serves, and returns when its context ends.
func TestRunServesUntilItsContextEnds(t *testing.T) {
	s := startServer(t)
	ctx, cancel := context.WithTimeout(context.Background(), routeArmWait+2*routeStopWait)
	defer cancel()
	client, err := lib.Connect(ctx, s.ClientURL(), lib.WithName("notify-gateway"))
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	n, err := NewGchatNotifier(&fakeNotifyPoster{landsIn: testHome + "/threads/T1"}, testHome, nil)
	if err != nil {
		t.Fatal(err)
	}
	runCtx, stopRun := context.WithCancel(ctx)
	done := make(chan struct{})
	go func() { n.Run(runCtx, client); close(done) }()

	agent, err := connectTest(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer agent.Close()
	body, _ := json.Marshal(lib.NotifyRequest{Text: "x"})
	// Run binds its route on its own goroutine; under the race detector on
	// a loaded runner that took longer than the 5 s twenty probes gave it.
	var answered bool
	for deadline := time.Now().Add(routeArmWait); !answered && time.Now().Before(deadline); {
		in, _ := agent.SubscribeSync(lib.NotifyReplyPrefix + "run")
		_ = agent.PublishRequest(lib.NotifySubjectGchat, lib.NotifyReplyPrefix+"run", body)
		if _, err := in.NextMsg(250 * time.Millisecond); err == nil {
			answered = true
		}
		_ = in.Unsubscribe()
	}
	if !answered {
		t.Fatal("Run never armed the route")
	}
	stopRun()
	select {
	case <-done:
	case <-time.After(routeStopWait):
		t.Fatal("Run did not return after its context ended")
	}
}

// A bind that cannot succeed (the client is closed) is retried, not given
// up on, until the context ends.
func TestRunRetriesAFailedBind(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	client, err := lib.Connect(ctx, s.ClientURL(), lib.WithName("notify-gateway"))
	if err != nil {
		t.Fatal(err)
	}
	client.Close()
	n, err := NewGchatNotifier(&fakeNotifyPoster{}, testHome, nil)
	if err != nil {
		t.Fatal(err)
	}
	runCtx, stopRun := context.WithTimeout(ctx, 2500*time.Millisecond)
	defer stopRun()
	started := time.Now()
	n.Run(runCtx, client)
	if elapsed := time.Since(started); elapsed < 2*time.Second {
		t.Errorf("Run returned after %s; a failed bind must be retried until the context ends", elapsed)
	}
}

// A poster that returns no message name still gets exactly one answer for a
// text that takes several chunks: the guard is whether it answered, not the
// name it got back.
func TestNotifyAnswersOnceWhenThePostHasNoName(t *testing.T) {
	p := &fakeNotifyPoster{noName: true, landsIn: testHome + "/threads/T1"}
	serveJSON(t, newTestNotifier(t, p), lib.NotifyRequest{Text: strings.Repeat("word ", discordChunk)})
	if got := len(p.all()); got < 2 {
		t.Fatalf("posted %d chunks; the test needs a text that takes several", got)
	}
}

// A request that fails after its requester stopped waiting is logged as lost:
// the requester exited "outcome unknown" and recorded it as possibly posted,
// so the refusal it never hears is the one record of the loss. Before the
// deadline the same failure is an ordinary refusal the requester hears.
func TestNotifyLogsARequestThatFailsAfterItsRequesterGaveUp(t *testing.T) {
	for _, tc := range []struct {
		name     string
		deadline time.Time
		wantLost bool
	}{
		{"past its deadline", time.Now().Add(-time.Second), true},
		{"inside its deadline", time.Now().Add(time.Minute), false},
		{"no deadline given", time.Time{}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logs bytes.Buffer
			n, err := NewGchatNotifier(&fakeNotifyPoster{failAt: 1}, testHome, slog.New(slog.NewTextHandler(&logs, nil)))
			if err != nil {
				t.Fatal(err)
			}
			var got lib.NotifyReply
			n.post(notifyJob{req: lib.NotifyRequest{Text: "nightly audit: 3 findings\nmore"},
				answer: func(r lib.NotifyReply) { got = r }, deadline: tc.deadline})
			if got.Error == "" {
				t.Fatalf("reply = %+v, want the post failure", got)
			}
			lost := strings.Contains(logs.String(), "notify lost")
			if lost != tc.wantLost {
				t.Fatalf("logged lost = %v, want %v; logs:\n%s", lost, tc.wantLost, logs.String())
			}
			if lost && !strings.Contains(logs.String(), "nightly audit: 3 findings") {
				t.Errorf("the lost line does not name the text's first line:\n%s", logs.String())
			}
		})
	}
}

// The CLI tells the gateway how long it waits, so the gateway can tell a
// refusal the requester hears from one it does not.
func TestNotifyRequestCarriesTheWait(t *testing.T) {
	n := newTestNotifier(t, &fakeNotifyPoster{})
	n.jobs = make(chan notifyJob, 1)
	body, _ := json.Marshal(lib.NotifyRequest{Text: "x", WaitMillis: 60000})
	before := time.Now()
	n.handle(&nats.Msg{Subject: lib.NotifySubjectGchat, Reply: lib.NotifyReplyPrefix + "r", Data: body})
	job := <-n.jobs
	if d := job.deadline.Sub(before); d < 59*time.Second || d > 61*time.Second {
		t.Fatalf("deadline is %s after receipt, want the request's 60s", d)
	}
}

type fakeConversations struct {
	mu       sync.Mutex
	contexts map[string]string
	err      error
	posts    []notifyPost
	// rendersChat, edits and chats: see PostMessage. failEdits fails
	// every EditMessage as a message that is gone; transientEdits fails the
	// next N as a rate limit would.
	rendersChat    bool
	failEdits      bool
	transientEdits int
	// failPosts fails every Post (and so every PostMessage).
	failPosts bool
	edits     []notifyPost
	chats     []*chatmsg.Message
	// marks records MarkConversation calls as "conversation ask/settle",
	// then "@update" for a keyed request, with postsAtMark the number of
	// posts made by then.
	marks       []string
	postsAtMark []int
	// kept records KeepReport calls as "conversation root text",
	// keptMessages the message each was kept with, and keptSources the
	// incident source.
	kept, keptMessages, keptSources []string
}

func (f *fakeConversations) KeepReport(conversation, root, message, text, incidentSource string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.kept = append(f.kept, conversation+" "+root+" "+text)
	f.keptMessages = append(f.keptMessages, message)
	f.keptSources = append(f.keptSources, incidentSource)
}

func (f *fakeConversations) MarkConversation(conversation, update string, mark MarkState) {
	f.mu.Lock()
	defer f.mu.Unlock()
	entry := conversation + " " + mark.Ask + "/" + mark.Settle
	if update != "" {
		entry += "@" + update
	}
	f.marks = append(f.marks, entry)
	f.postsAtMark = append(f.postsAtMark, len(f.posts))
}

func (f *fakeConversations) ConversationContext(_ context.Context, key string) (string, error) {
	return f.contexts[key], f.err
}

func (f *fakeConversations) Post(conversation, text string) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failPosts {
		return "", errors.New("fake post failure")
	}
	f.posts = append(f.posts, notifyPost{thread: conversation, text: text})
	return conversation + "/messages/c" + string(rune('0'+len(f.posts))), nil
}

// PostMessage and EditMessage lay a chat message out when rendersChat is
// set (recorded in chats, with the post or edit), and answer ErrTextOnly
// otherwise, as a backend that renders none does.
func (f *fakeConversations) PostMessage(conversation string, m OutMessage) (string, error) {
	if m.Chat != nil && !f.rendersChat {
		return "", ErrTextOnly
	}
	id, err := f.Post(conversation, m.Text)
	f.mu.Lock()
	f.chats = append(f.chats, m.Chat)
	f.mu.Unlock()
	return id, err
}

func (f *fakeConversations) EditMessage(conversation, messageID string, m OutMessage) error {
	if m.Chat != nil && !f.rendersChat {
		return ErrTextOnly
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failEdits {
		return fmt.Errorf("%w: fake", ErrMessageGone)
	}
	if f.transientEdits > 0 {
		f.transientEdits--
		return errors.New("fake transient failure")
	}
	f.edits = append(f.edits, notifyPost{thread: messageID, text: m.Text})
	f.chats = append(f.chats, m.Chat)
	return nil
}

const (
	testConversation = "gchat:spaces/OTHER/threads/T7"
	testContext      = "ctx-0011aabb"
)

// A request aimed at a conversation posts there, through the gateway's own
// adapter, when the conversation's session record carries the request's
// context id: the card's answer goes back to the thread that asked, which
// need not be in the home space.
func TestNotifyPostsIntoALiveConversationWithItsContext(t *testing.T) {
	conv := &fakeConversations{contexts: map[string]string{testConversation: testContext}}
	home := &fakeNotifyPoster{}
	n := newTestNotifier(t, home)
	n.SetConversations(conv)
	got := serveJSON(t, n, lib.NotifyRequest{Text: "3 nodes", Conversation: testConversation, ContextID: testContext})
	if got.Error != "" || got.MessageID == "" || got.ThreadID != testConversation {
		t.Fatalf("reply = %+v, want a post into the conversation", got)
	}
	if len(conv.posts) != 1 || conv.posts[0] != (notifyPost{thread: testConversation, text: "3 nodes"}) {
		t.Fatalf("conversation posts = %+v", conv.posts)
	}
	if len(home.all()) != 0 {
		t.Fatalf("home posts = %+v, want none", home.all())
	}
}

// Anything but a live conversation with that context is refused before any
// post, with one refusal whatever the reason.
func TestNotifyRefusesAConversationItCannotMatch(t *testing.T) {
	for _, tc := range []struct {
		name string
		conv *fakeConversations
		req  lib.NotifyRequest
		want string
	}{
		{"another conversation's context", &fakeConversations{contexts: map[string]string{testConversation: "ctx-other"}},
			lib.NotifyRequest{Conversation: testConversation, ContextID: testContext}, notifyConversationRefused},
		{"no session record", &fakeConversations{contexts: map[string]string{}},
			lib.NotifyRequest{Conversation: testConversation, ContextID: testContext}, notifyConversationRefused},
		{"an unreadable record", &fakeConversations{err: errors.New("kv down")},
			lib.NotifyRequest{Conversation: testConversation, ContextID: testContext}, notifyRecordUnreadable},
		{"another backend's conversation", &fakeConversations{contexts: map[string]string{"slack:C1/1.2": testContext}},
			lib.NotifyRequest{Conversation: "slack:C1/1.2", ContextID: testContext}, "not on this route's backend"},
		{"no context id", &fakeConversations{contexts: map[string]string{testConversation: ""}},
			lib.NotifyRequest{Conversation: testConversation}, "needs both"},
		{"a thread as well", &fakeConversations{contexts: map[string]string{testConversation: testContext}},
			lib.NotifyRequest{Conversation: testConversation, ContextID: testContext, Thread: testHome + "/threads/T"}, "not both"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			n := newTestNotifier(t, &fakeNotifyPoster{})
			n.SetConversations(tc.conv)
			tc.req.Text = "report"
			got := serveJSON(t, n, tc.req)
			if !strings.Contains(got.Error, tc.want) || got.MessageID != "" {
				t.Fatalf("reply = %+v, want a refusal containing %q", got, tc.want)
			}
			if len(tc.conv.posts) != 0 {
				t.Fatalf("posted %+v", tc.conv.posts)
			}
		})
	}
	n := newTestNotifier(t, &fakeNotifyPoster{})
	if got := serveJSON(t, n, lib.NotifyRequest{Text: "x", Conversation: testConversation, ContextID: testContext}); got.Error != notifyNoConversations {
		t.Fatalf("reply = %+v, want the not-armed refusal from a notifier without conversations", got)
	}
}

// A record that can't be read, or a stopping gateway, is a refusal the
// sender waits out (Retry), and says nothing about the conversation; no
// record or the wrong context is the one refusal, and not a retry.
func TestATransientRefusalAsksTheSenderToWait(t *testing.T) {
	n := newTestNotifier(t, &fakeNotifyPoster{})
	n.SetConversations(&fakeConversations{err: errors.New("kv down")})
	got := serveJSON(t, n, lib.NotifyRequest{Text: "report", Conversation: testConversation, ContextID: testContext})
	if !got.Retry || got.Error != notifyRecordUnreadable {
		t.Fatalf("unreadable record: reply = %+v, want a retry", got)
	}
	n = newTestNotifier(t, &fakeNotifyPoster{})
	n.SetConversations(&fakeConversations{contexts: map[string]string{}})
	got = serveJSON(t, n, lib.NotifyRequest{Text: "report", Conversation: testConversation, ContextID: testContext})
	if got.Retry || got.Error != notifyConversationRefused {
		t.Fatalf("no record: reply = %+v, want the one refusal and no retry", got)
	}
	n = newTestNotifier(t, &fakeNotifyPoster{})
	n.SetConversations(&fakeConversations{err: fmt.Errorf("session x: %w: bad json", errRecordUndecodable)})
	got = serveJSON(t, n, lib.NotifyRequest{Text: "report", Conversation: testConversation, ContextID: testContext})
	if got.Retry || got.Error != notifyConversationRefused {
		t.Fatalf("a record that doesn't decode: reply = %+v, want the one refusal and no retry", got)
	}
}

// With no home channel the route serves conversation requests and refuses
// a home post.
func TestNotifyWithNoHomeServesConversationsOnly(t *testing.T) {
	n, err := NewGchatNotifier(&fakeNotifyPoster{}, "", nil)
	if err != nil {
		t.Fatalf("NewGchatNotifier with no home: %v", err)
	}
	conv := &fakeConversations{contexts: map[string]string{testConversation: testContext}}
	n.SetConversations(conv)
	if got := serveJSON(t, n, lib.NotifyRequest{Text: "alert"}); got.Error != notifyNoHome || got.Kept {
		t.Fatalf("home post reply = %+v, want refused", got)
	}
	if got := serveJSON(t, n, lib.NotifyRequest{Text: "3 nodes", Conversation: testConversation, ContextID: testContext}); got.Error != "" {
		t.Fatalf("conversation post reply = %+v, want posted", got)
	}
}

// The gateway's side reads the session record's context id from its
// registry, and "" for a conversation it holds no record for.
func TestTheGatewaysConversationsReadTheSessionRecord(t *testing.T) {
	r := startRig(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := r.g.reg.Create(ctx, &SessionRecord{Key: testConversation, ContextID: testContext}); err != nil {
		t.Fatal(err)
	}
	conv := r.g.Conversations(r.adapter)
	if got, err := conv.ConversationContext(ctx, testConversation); err != nil || got != testContext {
		t.Fatalf("ConversationContext = %q, %v; want %q", got, err, testContext)
	}
	if got, err := conv.ConversationContext(ctx, "gchat:spaces/NONE/threads/X"); err != nil || got != "" {
		t.Fatalf("ConversationContext(unknown) = %q, %v; want empty", got, err)
	}
}

type blockingConversations struct {
	fakeConversations
	entered chan struct{}
	release chan struct{}
}

func (b *blockingConversations) ConversationContext(ctx context.Context, key string) (string, error) {
	select {
	case b.entered <- struct{}{}:
	default:
	}
	<-b.release
	return b.fakeConversations.ConversationContext(ctx, key)
}

// A slow session record lookup runs in the worker, not on the NATS subscription's
// delivery goroutine, so it does not hold the acceptance of subsequent requests.
func TestBlockingConversationLookupDoesNotHoldFollowingHomeRequestAcceptance(t *testing.T) {
	s := startServer(t)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	client, err := lib.Connect(ctx, s.ClientURL(), lib.WithName("notify-gateway"))
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()

	entered := make(chan struct{}, 1)
	release := make(chan struct{})

	conv := &blockingConversations{
		fakeConversations: fakeConversations{contexts: map[string]string{testConversation: testContext}},
		entered:           entered,
		release:           release,
	}
	poster := &fakeNotifyPoster{}
	n := newTestNotifier(t, poster)
	n.SetConversations(conv)

	sub, err := n.Start(client)
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Stop()
	defer close(release)

	agent, err := connectTest(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer agent.Close()

	// 1. Send conversation request.
	convReq, _ := json.Marshal(lib.NotifyRequest{Text: "conv text", Conversation: testConversation, ContextID: testContext})
	if err := agent.PublishRequest(lib.NotifySubjectGchat, lib.NotifyReplyPrefix+"conv", convReq); err != nil {
		t.Fatal(err)
	}

	// Wait until ConversationContext is entered.
	select {
	case <-entered:
	case <-time.After(5 * time.Second):
		t.Fatal("ConversationContext was not entered")
	}

	// 2. While ConversationContext is still blocked, send home request.
	homeReq, _ := json.Marshal(lib.NotifyRequest{Text: "home text"})
	if err := agent.PublishRequest(lib.NotifySubjectGchat, lib.NotifyReplyPrefix+"home", homeReq); err != nil {
		t.Fatal(err)
	}

	// Assert that home request is accepted into n.jobs while release is still unclosed!
	select {
	case job := <-n.jobs:
		if job.req.Text != "home text" {
			t.Fatalf("queued job text = %q, want %q", job.req.Text, "home text")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("home request was not accepted while ConversationContext was blocked")
	}
}

// If Stop runs while ConversationContext is in flight, the post does not start
// after Stop: when the lookup completes, the job is refused with the stopping
// refusal and no message is posted into the conversation.
func TestConversationLookupDoesNotPostWhenStopping(t *testing.T) {
	s := startServer(t)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	client, err := lib.Connect(ctx, s.ClientURL(), lib.WithName("notify-gateway"))
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()

	entered := make(chan struct{}, 1)
	release := make(chan struct{})

	conv := &blockingConversations{
		fakeConversations: fakeConversations{contexts: map[string]string{testConversation: testContext}},
		entered:           entered,
		release:           release,
	}
	poster := &fakeNotifyPoster{}
	n := newTestNotifier(t, poster)
	n.SetConversations(conv)

	sub, err := n.Start(client)
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Stop()
	var releaseOnce sync.Once
	defer releaseOnce.Do(func() { close(release) })

	agent, err := connectTest(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer agent.Close()

	in, err := agent.SubscribeSync(lib.NotifyReplyPrefix + ">")
	if err != nil {
		t.Fatal(err)
	}

	convReq, _ := json.Marshal(lib.NotifyRequest{Text: "conv text", Conversation: testConversation, ContextID: testContext})
	if err := agent.PublishRequest(lib.NotifySubjectGchat, lib.NotifyReplyPrefix+"conv", convReq); err != nil {
		t.Fatal(err)
	}

	select {
	case <-entered:
	case <-time.After(5 * time.Second):
		t.Fatal("ConversationContext was not entered")
	}

	stopped := make(chan struct{})
	go func() {
		sub.Stop()
		close(stopped)
	}()

	// Wait until sub.Stop has marked the notifier stopping; it then waits on
	// the worker, which is parked in the lookup.
	waitFor(t, "Stop to mark the notifier stopping", n.isStopping)

	// Release the blocked ConversationContext lookup.
	releaseOnce.Do(func() { close(release) })

	msg, err := in.NextMsg(2 * time.Second)
	if err != nil {
		t.Fatalf("conversation request not answered: %v", err)
	}
	var got lib.NotifyReply
	if err := json.Unmarshal(msg.Data, &got); err != nil {
		t.Fatalf("unmarshaling reply: %v", err)
	}
	if got.Error != notifyStoppingRefusal || !got.Retry {
		t.Fatalf("reply = %+v, want %q marked retry", got, notifyStoppingRefusal)
	}

	select {
	case <-stopped:
	case <-time.After(notifyStopGrace):
		t.Fatal("Stop did not complete cleanly")
	}

	conv.mu.Lock()
	defer conv.mu.Unlock()
	if len(conv.posts) != 0 {
		t.Fatalf("conv.posts = %v, want 0 posts after Stop", conv.posts)
	}
}

// TestARecordThatDoesntDecodeIsMarkedAsSuch: the registry marks a record that
// exists and doesn't decode, so the notify route can tell it from an
// unreachable bucket.
func TestARecordThatDoesntDecodeIsMarkedAsSuch(t *testing.T) {
	r := startRig(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	kv, err := r.client.KV(ctx, lib.SessionStateBucket)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Put(ctx, kvKey(testConversation), []byte("not json")); err != nil {
		t.Fatal(err)
	}
	if _, err := r.g.reg.Get(ctx, testConversation); !errors.Is(err, errRecordUndecodable) {
		t.Fatalf("Get = %v, want errRecordUndecodable", err)
	}
}

// TestARequestWhileStoppingIsARetry: a request that reaches the route after
// it began stopping, and one the worker takes off the queue then, are both
// answered with the stopping refusal marked retry, which the CLI turns into
// "route unavailable" rather than a failure charged to the destination.
func TestARequestWhileStoppingIsARetry(t *testing.T) {
	t.Parallel()
	s := startServer(t)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	client, err := lib.Connect(ctx, s.ClientURL(), lib.WithName("notify-gateway"))
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	poster := &blockingPoster{release: make(chan struct{})}
	n, err := NewGchatNotifier(poster, testHome, nil)
	if err != nil {
		t.Fatal(err)
	}
	sub, err := n.Start(client)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { sub.Stop() }()
	agent, err := connectTest(s.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	defer agent.Close()
	in, err := agent.SubscribeSync(lib.NotifyReplyPrefix + ">")
	if err != nil {
		t.Fatal(err)
	}
	body, _ := json.Marshal(lib.NotifyRequest{Text: "x"})
	// One the worker holds, one queued behind it.
	for i := 0; i < 2; i++ {
		if err := agent.PublishRequest(lib.NotifySubjectGchat, lib.NotifyReplyPrefix+"s", body); err != nil {
			t.Fatal(err)
		}
	}
	_ = agent.Flush()
	time.Sleep(300 * time.Millisecond)
	// Stopping, with the subscription still up (Stop itself would drain the
	// queue first): a new request, and the queued one once the worker frees.
	n.mu.Lock()
	n.stopping = true
	n.mu.Unlock()
	if err := agent.PublishRequest(lib.NotifySubjectGchat, lib.NotifyReplyPrefix+"s", body); err != nil {
		t.Fatal(err)
	}
	_ = agent.Flush()
	close(poster.release)
	retries := 0
	for i := 0; i < 3; i++ {
		msg, err := in.NextMsg(3 * time.Second)
		if err != nil {
			t.Fatalf("answer %d: %v", i+1, err)
		}
		var got lib.NotifyReply
		_ = json.Unmarshal(msg.Data, &got)
		switch {
		case got.MessageID != "":
		case got.Error == notifyStoppingRefusal && got.Retry:
			retries++
		default:
			t.Fatalf("answer %d = %+v, want the post or a stopping refusal marked retry", i+1, got)
		}
	}
	if retries != 2 {
		t.Fatalf("%d stopping refusals marked retry, want 2 (the new request and the queued one)", retries)
	}
}

// A card's report posted into a chat thread is kept under the thread's key
// with no task named, for the reply under it; a note without the report
// mark is not kept, and a post into a key every top-level message shares
// (a thread-less DM) is not a thread, so it is not kept either. The report
// is kept with the id of the post it landed as, which a click on that post
// names.
func TestAChatThreadReportIsKeptUnderItsKeyAlone(t *testing.T) {
	conv := &fakeConversations{contexts: map[string]string{"slack:C1/1699.1": "ctx-1", "slack:dm/D1": "ctx-2"}}
	n := newTestSlackNotifier(t, &fakeNotifyPoster{})
	n.SetConversations(conv)
	var posted []string
	for _, req := range []lib.NotifyRequest{
		{Text: "np-quartz-7 is at 92%", Conversation: "slack:C1/1699.1", ContextID: "ctx-1", Report: true},
		{Text: "⏳ reading pod state", Conversation: "slack:C1/1699.1", ContextID: "ctx-1"},
		{Text: "a report in a DM", Conversation: "slack:dm/D1", ContextID: "ctx-2", Report: true},
	} {
		got := serveJSON(t, n, req)
		if got.Error != "" || got.MessageID == "" {
			t.Fatalf("reply = %+v, want a post for %q", got, req.Text)
		}
		posted = append(posted, got.MessageID)
	}
	want := []string{"slack:C1/1699.1  np-quartz-7 is at 92%"}
	if !reflect.DeepEqual(conv.kept, want) {
		t.Fatalf("kept = %q, want %q", conv.kept, want)
	}
	if !reflect.DeepEqual(conv.keptMessages, posted[:1]) {
		t.Fatalf("kept with the messages %q, want the report's post %q", conv.keptMessages, posted[:1])
	}
}

// A report sent with an update key that already has a message in the thread
// edits that message, and is kept with the id of the edited message: the
// one a click on its buttons names.
func TestAKeyedReportEditIsKeptWithTheEditedMessage(t *testing.T) {
	conv := &fakeConversations{contexts: map[string]string{"slack:C1/1699.1": "ctx-1"}}
	n := newTestSlackNotifier(t, &fakeNotifyPoster{})
	n.SetConversations(conv)
	var posted []string
	for _, text := range []string{"the report", "the report, edited"} {
		got := serveJSON(t, n, lib.NotifyRequest{Text: text, Conversation: "slack:C1/1699.1", ContextID: "ctx-1", Report: true, Update: "card-1"})
		if got.Error != "" || got.MessageID == "" {
			t.Fatalf("reply = %+v, want a post for %q", got, text)
		}
		posted = append(posted, got.MessageID)
	}
	if posted[0] != posted[1] {
		t.Fatalf("the keyed report landed as %q, want one message edited in place", posted)
	}
	if !reflect.DeepEqual(conv.keptMessages, posted) {
		t.Fatalf("kept with the messages %q, want the edited message both times %q", conv.keptMessages, posted)
	}
}
